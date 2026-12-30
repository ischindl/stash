"""Run scheduled agents on their cron.

The beat task fires every minute and is a pure dispatcher: it finds agents
whose cron tick is due, consumes the tick, applies the cheap gates (credits,
credential, pending changes), and hands each eligible run to
`run_scheduled_agent` on the heavy queue — a headless agent turn runs for
minutes and must not hold a default-queue slot. The agent's own turn lock
(Redis) prevents overlap with an in-flight run.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from croniter import croniter

from ..celery_app import celery
from ._celery_helpers import run_async

if TYPE_CHECKING:
    # The services module pulls the pool, and this file is imported by the beat
    # dispatcher before a pool exists, so every `..services` import here is a lazy
    # one inside the function that needs it. The run-account types appear in two
    # signatures, which is the only place the name has to be known without being
    # imported.
    from ..services import agent_run_accounts

logger = logging.getLogger(__name__)


# A lane whose `started` is older than the longest run a task may legally take has
# no live worker behind it. Neither rescuer can catch a child killed by the hard
# time limit, the memory-recycle, or a SIGKILL, so age is the only evidence left,
# and it has to be measured against the ceiling a live run may still be under —
# not against one lane's own wall: the developer-platform lane is bounded by its
# turn timeout, the personal-wiki lane by this worker ceiling, and reaping on the
# smaller of the two would fail a run that is genuinely executing.
REAP_STRIKE_AGE_SECONDS = celery.conf.task_time_limit

# A wall-cut part requeues itself at most this many times per claim. The requeues run
# unmetered (`metered=False` since STAS-555), so no allowance rations them and the
# endpoint gauge bounds concurrency rather than repetition; without this counted bound a
# part that cannot fit its wall would re-dispatch forever, which is worse than the idle
# the requeue exists to fix. Two requeues at a 1410 s wall is about 47 minutes of box
# time per slot per claim, then the slot waits for a real coordinator dispatch.
MAX_PART_CUT_REQUEUES = 2


def _is_due(cron: str, last_run: datetime | None, now: datetime) -> bool:
    """True if a cron tick falls in (last_run, now]. Never fires on the very
    first sight of an agent — the baseline is 'now', so it starts next tick."""
    base = last_run or now
    try:
        nxt = croniter(cron, base).get_next(datetime)
    except (ValueError, KeyError):
        logger.warning("agent schedule: bad cron %r", cron)
        return False
    return nxt <= now


def _run_guarded(
    agent_uuid: UUID, metered: bool, run: Coroutine[Any, Any, None], part_id: str | None = None
) -> None:
    """Run one of the two harness-run bodies, resolving the lane if the body
    escapes it.

    `mark_run` promises that every path after `started` resolves the outcome, and
    the coroutine keeps that promise with its `except` and `finally`. Neither of
    them can catch this class of exit: Celery's prefork pool raises
    `SoftTimeLimitExceeded` from a SIGALRM handler, so the raise lands in the
    loop machinery under `run_async` — outside every frame of the coroutine.
    Measured on the founder stack on 2026-09-28: the RunFusion lane was stamped
    `started` at 12:51:57Z, its soft limit fired at 14:21:57Z, and a dispatch at
    14:03:19Z still deferred to it as a "curator run in flight" — the row stayed
    `started` and the lock stayed held until its TTL.

    So the guard sits outside `run_async`, and catches `BaseException` rather
    than `Exception`: a deploy's `CancelledError` leaves through the same hole,
    and the coroutine's `except Exception` cannot see it either. The exception is
    re-raised untouched — what Celery logs, retries, and pages on is the worker's
    own report of why the task died, and rewriting that would hide the timeout
    that is the actual finding.

    The escaped coroutine is not dead, only unscheduled: `run_until_complete`
    returns with its task still pending, and the next task this child runs
    resumes it — measured here, 2026-09-28: after the raise the task was still in
    `asyncio.all_tasks(loop)` and completed ("body-completed", its `finally` run)
    during the following unrelated `run_until_complete`. Two consequences are by
    design rather than accidents. A resumed run that really does finish may stamp
    `ran` over this guard's `failed`, which is the truth arriving late — the CAS
    only protects the other direction, a lane already resolved by the run itself.
    And the resumed run still holds its lane lock token: `_TurnLock.release`
    compares tokens, so its late release cannot delete a key the guard already
    dropped for the next dispatch.
    """
    try:
        run_async(run)
    except BaseException as exc:
        _resolve_escaped_run(agent_uuid, exc, metered=metered, part_id=part_id)
        raise


def _resolve_escaped_run(
    agent_uuid: UUID, exc: BaseException, *, metered: bool, part_id: str | None = None
) -> None:
    """Record and unlock a run that is never going to resolve its own lane.

    The write is the shared compare-and-set (`agent_service.resolve_started_runs`)
    because the lane may already have resolved itself — a run that recorded `ran`
    before the raise reached the loop, or a pre-STAS-317 row a contended dispatch
    had already stamped as its skip — and neither may be stamped over as a failure.

    Nothing here outranks the escaped exception. If the write fails, the lane is
    left `started` for the stranded-run sweep, which exists for exactly that, and
    the original exception still propagates. No alert goes out from here either:
    the propagated exception is the worker's loud report, `alert_stale_curators`
    pages if the outcome persists, and `send_alert` raising for missing Slack
    credentials must not cost the lane its resolution.
    """
    from ..services import agent_service, sprite_agent_service

    cause = f"agent run aborted before it resolved: {type(exc).__name__}: {exc}"
    try:
        flipped = run_async(
            agent_service.resolve_started_runs([agent_uuid], cause, metered=metered)
        )
    except BaseException:
        logger.exception(
            "escaped agent run: could not resolve lane %s — the stranded-run sweep owns it",
            agent_uuid,
        )
        return
    try:
        run_async(sprite_agent_service.drop_agent_run_lock(agent_uuid, part_id))
    except BaseException:
        logger.exception("escaped agent run: could not release lane %s's lock", agent_uuid)
    if flipped:
        logger.error("lane %s resolved by the run-escape guard: %s", agent_uuid, cause)


@celery.task(name="backend.tasks.agent_schedules.run_due")
def run_due() -> int:
    return run_async(_run_due())


@celery.task(name="backend.tasks.agent_schedules.run_scheduled_agent")
def run_scheduled_agent(agent_id: str, stamp: str, metered: bool = True) -> None:
    # The beat charged this tick only if it dispatched it, and only metered the
    # lane the platform pays for (`metered` is that answer, resolved from the
    # credential the run dials). Everything downstream that can refund has to be
    # told which of the two this was, or an unmetered local lane's crash would
    # hand back a credit that was never taken.
    agent_uuid = UUID(agent_id)
    _run_guarded(agent_uuid, metered, _run_scheduled_agent(agent_uuid, stamp, metered))


@celery.task(name="backend.tasks.agent_schedules.run_curator_now")
def run_curator_now(
    agent_id: str,
    full_history: bool = False,
    metered: bool = True,
    catchup: bool = False,
    platform_initiated: bool = False,
) -> None:
    agent_uuid = UUID(agent_id)
    _run_guarded(
        agent_uuid,
        metered,
        _run_curator_now(agent_uuid, full_history, metered, catchup, platform_initiated),
    )


@celery.task(name="backend.tasks.agent_schedules.run_curator_part")
def run_curator_part(agent_id: str, part_id: str, metered: bool = True) -> None:
    """One part of a planned history drain: the digest phase over one window, and
    nothing else.

    Parts are dispatched by the coordinator (the curator run that planned the
    drain and each part's own completion), never by beat: beat dispatches
    `run_curator_now`, and Step 5's fan-out turns that dispatch into the plan. The
    id is a string for the same reason `run_curator_now` takes one — the Celery
    broker carries JSON, and a UUID is not JSON.

    Routed to `heavy` beside `run_curator_now`, and wrapped by the same
    `_run_guarded` with its `part_id`, so a worker timeout that escapes this body
    drops the PART's lane key and resolves the lane — the agent-wide compose key is
    untouched, because the part's guard can only speak for the part (Step 4)."""
    agent_uuid = UUID(agent_id)
    _run_guarded(
        agent_uuid,
        metered,
        _run_curator_part(agent_uuid, part_id, metered),
        part_id=part_id,
    )


async def _run_curator_now(
    agent_id: UUID,
    full_history: bool = False,
    metered: bool = True,
    catchup: bool = False,
    platform_initiated: bool = False,
) -> None:
    """A user-requested curator run: same execution as the daily tick, minus
    the due-check — the user is the trigger. The router already enforced the
    free-tier allowance and resolved credentials.

    `full_history` is the backfill: the run reads with no watermark, but the
    stored watermark is only advanced after success — a failed backfill must
    not have thrown away the incremental position.

    `metered=False` means the platform owes nothing for this tick, either because
    it initiated the run or because the lane dials the customer's own endpoint
    (`agent_auth.costs_platform_tokens`).

    `platform_initiated=True` says who triggered the run, which is what the
    switched-off-curator guard actually asks. It used to infer that from
    `metered=False`, and the two come apart as soon as a user-triggered run on a
    local endpoint is unmetered: the inference would answer "success" and run
    nothing, which is the silent no-op this card exists to remove."""
    from ..services import (
        agent_run_accounts,
        agent_service,
        scoped_curation_service,
        sprite_agent_service,
    )

    dispatch_started = time.monotonic()
    agent = await agent_service.get_agent_by_id(agent_id)
    workspace = await scoped_curation_service.workspace_for_agent(agent)
    try:
        async with _run_lock(agent, workspace):
            agent = await agent_service.get_agent_by_id(agent_id)
            await _run_curator_locked(
                agent, workspace, full_history, metered, catchup, platform_initiated
            )
    except sprite_agent_service.TurnInProgress:
        # No mark_run and no charge happened: leave the active run untouched.
        # The meter still gets its row, because this dispatch is over and an
        # operator asking what the week cost is asking about this dispatch too. It
        # writes the meter and NOT the `agents` row because that row is one shared
        # per-agent slot which the run still in flight owns and will itself
        # resolve; `agent_run_accounts` is append-only per dispatch, so a row here
        # describes this declined tick without writing over anybody's state.
        logger.info("agent schedule: curator %s is busy; skipping", agent_id)
        await agent_run_accounts.record(
            agent_id,
            "skipped",
            agent_run_accounts.RunAccount(
                lane=agent_run_accounts.lane_of(
                    workspace=workspace, is_curator=bool(agent["is_curator"])
                ),
                reason="already_running",
                wall_seconds=time.monotonic() - dispatch_started,
            ),
        )


def _run_lock(agent: dict, workspace, part_id: str | None = None):
    from ..services import agent_service, sprite_agent_service

    if workspace is not None:
        if part_id is not None:
            raise RuntimeError(
                f"curator {agent['id']}: the scoped lane has no parts — its descent cuts windows "
                "it reads one at a time inside one run, so a slot is a fact of the run's own cursor "
                "and never a turn to fan out; the fence is the upstream `scoped-curator-<id>` key"
            )
        # The developer-platform lane: this key is the fence its commit re-enters
        # under `scoped_lock_held`, so the name is upstream's and stays upstream's.
        # The TTL is that lane's own ceiling — the same number its `wait_for` wall
        # uses, resolved by the same resolver — because a lock that expired first
        # would let a second dispatch into a run still writing the wiki.
        # The TTL and the wall are deliberately two different numbers now: the wall
        # is the ceiling MINUS `RUN_COMMIT_RESERVE_SECONDS`, so a run stops and
        # commits before its fence expires, and shortening the fence to match the
        # wall would open the fence exactly while the commit is still in flight.
        return sprite_agent_service._TurnLock(
            f"scoped-curator-{agent['id']}", agent_service.turn_ceiling_seconds(agent)
        )
    # The personal-wiki lane has no other single-flight guard: its turn lock is
    # keyed by a per-run session id, so two runs of one agent never contend on it,
    # and the watermark CAS only refuses the clobber — it cannot stop a second paid
    # harness turn being spent on material the run in flight already read.
    # Upstream's body reads as if a fence were here (`curator is busy; skipping`);
    # this lock is that fence. Its TTL is the longest any task may legally take, so
    # it is never released while its own run is still executing. A named part gets
    # its own subject (`agent-run:<id>:part:<part_id>`), which is what lets two
    # parts of one curator run at once; the un-parted key means exactly what it
    # meant before parts existed.
    return sprite_agent_service.agent_run_lock(agent["id"], REAP_STRIKE_AGE_SECONDS, part_id)


async def _run_turn(agent, stamp, workspace, read, draining: bool = False, window=None):
    from ..services import sprite_agent_service

    if workspace is None:
        return await sprite_agent_service.run_scheduled(
            agent,
            stamp,
            read,
            draining=draining,
            # The personal turn reads through the edge its wall pays for, and no further.
            until=window.until.isoformat() if window is not None else None,
            # ... and it starts where that window STARTS, which is the row's watermark
            # unless the budget had to skip an instant too big to carry: the prompt's feed
            # command is built from this, so a skip the words never named is a group the
            # model reads again and spends the wall on (STAS-497).
            since=window.since if window is not None else None,
            # ... and its meter line names the characters that edge was cut to, so the
            # seconds a phase spent can be read against the work it was handed.
            feed_chars=window.characters if window is not None else None,
        )
    return await sprite_agent_service.run_scheduled(
        agent, stamp, read, workspace=workspace, scoped_lock_held=True, draining=draining
    )


async def _sample_personal_pass(
    agent, window, priced_seconds: float | None, *, on_grant: bool = False
) -> None:
    """File what one personal pass cost, so the next grant is priced rather than seeded.

    The personal lane had no calibration sample at all, and only the scoped lane filed
    one, so `curator_pass_samples` held zero rows and `personal_budget_of` answered from
    `SEED_SECONDS_PER_CHARACTER` for every personal run ever run — the founder lane's
    4 750-character grant on 2026-11-21 was that seed, over a pass that spent 778 s on
    1 735 characters. A grant that is never read back is not a price.

    A row prices the phase that consumed the read grant, on BOTH shapes of pass, and the
    two shapes differ in their DENOMINATOR alone. The numerator is `priced_seconds`, the
    span of the session the caller measured with
    `sprite_agent_service.read_phase_seconds`: the digest session on a two-phase lane, and
    on a lane whose `digest_provider` is NULL the run's one turn, which IS the read there —
    the wiki writer is a separable phase only where a digest session exists, so a row that
    subtracted it on the single-phase lane would price a phase that never happened. The
    writer's session is never the numerator on either shape: the grant is sized off
    `wall - PERSONAL_WRITE_RESERVE_SECONDS`, so a wall-shaped numerator charged the read
    with the seconds the grant refuses to buy. What differs by shape:

    * a pass that committed files those seconds over its OWN characters — the same number
      `_log_personal_pass` prints as `priced_seconds=`, so the meter line and the row cannot
      disagree;
    * a pass the wall cut committed nothing and knows only what it was handed, so it files
      them over the GRANT it was handed.

    Neither sample is ever ignored: `price` answers the most expensive row in its window and
    seeds only while that window is empty, so a filed rate IS the price whenever it is the
    dearest row in the window — it can sit above the seed and shrink a later grant, and only
    a dearer measured row already in the window outprices it.

    The two directions differ too. A committed pass's rate is what a character cost it, and
    a cut pass's rate is a price of the READ: a digest that got through less than it was
    handed files fewer seconds per granted character than the truth, so a lane whose passes
    all get cut sees its grant rise until its clamp stops it and never rises past it:
    `CURATOR_MAX_PASS_INPUT_CHARS` at the deployment default, or the row's own
    `max_pass_input_chars` when it carries one. That clamp is the whole bound on the rise,
    and a cheaper rate only ever clears `personal_budget_of`'s minimum-group refusal,
    never trips it. What the rise does NOT do
    is shorten the writer: the wall still cuts a lane whose writer cannot finish inside it.

    The key is `key_from_configuration(agent)` — the key the grant itself was priced at,
    which is the scoped lane's `route_class:curator_wiki` too. One bucket, so a personal
    row prices the scoped lane's passes as well, and `price` being a max moves both lanes
    together.
    """
    from ..services import curator_calibration

    characters = window.budget if on_grant else window.characters
    if characters <= 0:
        logger.warning(
            "agent schedule: personal curator %s was handed a grant of %s characters and "
            "left the calibration untaught",
            agent["id"],
            characters,
        )
        return
    if priced_seconds is None or priced_seconds <= 0:
        logger.warning(
            "agent schedule: personal curator %s wrote no reading-phase events to price "
            "and left the calibration untaught",
            agent["id"],
        )
        return
    await curator_calibration.observe(
        await curator_calibration.key_from_configuration(agent), characters, priced_seconds
    )


async def _file_personal_cut(agent, window, run_stamp: str) -> None:
    """Measure the reading phase a cut run was left with, then file what it learned.

    A function of its own because one of its two callers cannot await it where it stands:
    see the shield comment in `_run_curator_locked`. It is the ONLY place the cut shape
    learns its seconds, so the meter and the row of a finishing pass and this row of a cut
    one all read the same one measurement.
    """
    from ..services import sprite_agent_service

    seconds = await sprite_agent_service.read_phase_seconds(agent, run_stamp)
    await _sample_personal_pass(agent, window, seconds, on_grant=True)


def _log_personal_pass(agent_id, through, window, priced_seconds) -> None:
    """The one line that says what a personal pass actually read and what it cost.

    The personal lane's body writes no INFO record of its own, so until now a run that
    committed 900 characters and a run that committed none were told apart only by the
    watermark row. `characters` is the batch's own size, never the budget it was priced
    at: the two disagree whenever the feed ends mid-window, and a meter that printed the
    budget would report work that was never done.

    `priced_seconds` IS the seconds the calibration row files for this pass, printed through
    `%s` so a pass whose reading phase never spoke shows `None` rather than a substitute.
    It is the row's own number and nothing else's: the bracket line's `wall=` stays the
    whole run, which is a different quantity and the reason this field had to be named.
    """
    logger.info(
        "agent schedule: personal curator %s committed through=%s characters=%s budget=%s"
        " priced_seconds=%s",
        agent_id,
        through.at,
        window.characters,
        window.budget,
        priced_seconds,
    )


async def _pending_input(agent: dict, workspace) -> bool:
    from ..services import curation_service, scoped_curation_inputs

    if workspace is not None:
        return await scoped_curation_inputs.has_pending(agent, workspace)
    owner = UUID(str(agent["user_id"]))
    # A drain in flight owns the answer: its backlog is what is pending, and the watermark
    # says nothing about how much of it is left. No drain pair means no drain, and the
    # question stays the one it always was — the release-0 check on a curator that has
    # never run answers through this same unmodified path.
    position = curation_service.readout_position_of(agent)
    return await curation_service.has_changes_since(owner, owner, position, agent["curator_wiki"])


async def _commit_personal_drain(agent, watermark_read, drain, through) -> None:
    """Commit where one personal-lane pass read, on the drain's own pair.

    The personal lane has no checkpoint inside the turn — one turn reads one batch — so the
    boundary the run earned IS its committed pass. It then moves the same fenced primitive
    the scoped lane moves per pass, so neither lane can advance a drain the other holds,
    and the watermark is not written here: this run read from before it, and
    `mark_curated` would refuse that as a regression, which is the log line this card was
    opened on.

    A boundary that stopped INSIDE the instant the drain stood on cannot be stored: the
    pair has no event half, so writing the instant would claim the whole tie was read.
    That is one instant's events outweighing one pass's budget, and it raises with the
    ceiling named rather than leaving a plateau for the next dispatch to repeat.
    """
    from ..database import get_pool
    from ..services import agent_service

    agent_id = UUID(str(agent["id"]))
    read_at, read_cursor = drain if drain is not None else (None, {})
    if through.at is None:
        raise RuntimeError(
            f"curator {agent_id} drain committed no position: the feed read nothing and "
            "offered no boundary to advance to"
        )
    if read_at is not None and through.at <= read_at:
        raise RuntimeError(
            f"curator {agent_id} cannot drain past {read_at}: the events packed into that"
            " one instant outweigh what one pass of this run's input budget can hold, and"
            " the drain pair cannot record a position inside an instant — raise the"
            " curator's turn ceiling"
        )
    async with get_pool().acquire() as conn, conn.transaction():
        await agent_service.advance_drain(conn, agent_id, read_at, read_cursor, through.at, {})
        if not await _pending_input(
            {**agent, "drain_through": through.at, "drain_cursor": {}}, None
        ):
            # fenced on where this transaction just PUT the drain, not on the pair the pass
            # read: the advance above moved it, and a hand-off fenced on the old pair would
            # refuse the run's own commit — the scoped lane updates its `drain` after every
            # checkpoint for exactly this reason, and the personal lane has its checkpoint
            # and its hand-off inside one function.
            await agent_service.finish_drain(
                conn, agent_id, through.at, {}, watermark_read, through
            )

    # The drain-rate meter, now on the personal lane too. `curator pass=` was scoped-only,
    # so a personal-lane run that committed a pass left no per-pass line and its progress
    # was only readable from the row (the reason AC (a) was unobservable on the copy, whose
    # curator runs on this lane). One line per committed drain pass; the personal lane has
    # one turn and so one commit, hence pass=1, and it reports only what this function
    # actually knows - the boundary and the lane. No `characters=` or `scopes=`: this lane
    # never counted them. The prefix `curator pass=` never contains `curator <id> turn `, so
    # `_turn_bracket`'s record filter cannot pick it up.
    logger.info(
        "curator pass=1 agent=%s committed_through=%s lane=personal",
        agent_id,
        through.at.isoformat() if through.at is not None else None,
    )


async def _run_curator_locked(agent, workspace, full_history, metered, catchup, platform_initiated):
    from ..services import (
        agent_run_accounts,
        agent_service,
        curation_service,
        sprite_agent_service,
    )

    agent_id = UUID(str(agent["id"]))
    # Named at the entry, before the first guard can return: the fan-out branch below
    # resolves a charged run without ever reaching the turn clock, and a run that
    # charged the month on a dispatch with no clock at all would file an estimate it
    # could have measured.
    locked_started = time.monotonic()
    # A platform-triggered pass (first-day, catch-up) is only for a curator the
    # user left switched on. The question is the TRIGGER, so it reads the trigger:
    # inferring it from `metered` would misanswer the moment a user-triggered run
    # is unmetered for costing the platform nothing, turning a legitimate manual
    # run into a task that reports `started` and does nothing.
    if platform_initiated and agent["run_mode"] != "scheduled":
        logger.info(
            "agent schedule: curator %s declined its pass guard=curator_off run_mode=%s",
            agent_id,
            agent["run_mode"],
        )
        await agent_service.record_chain_stop(agent_id, "curator_off")
        return
    if catchup:
        # `_chain_permitted` writes its own line for the cost question it answers, so the
        # guards that remain here are the ones that would otherwise return in silence.
        if not await _chain_permitted(agent, workspace):
            return
        if not await _pending_input(agent, workspace):
            logger.info(
                "agent schedule: curator %s declined its catch-up pass guard=no_pending_input",
                agent_id,
            )
            await agent_service.record_chain_stop(agent_id, "no_pending_input")
            return
    # The compare-and-set anchor for the watermark is the stored position this run
    # actually loaded — captured BEFORE the drain pair below replaces what the run READS,
    # which must not change what the run may write against.
    read = curation_service.position_of(agent)
    # A personal lane further behind than one part window gets its drain seeded here, on the
    # one codepath every scheduled personal dispatch reaches. Until now the only personal
    # seeder was the branch below, gated on `full_history` — a flag the developer backfill
    # route is the sole producer of — so a lane nobody buttoned never entered drain mode at
    # any age, and spent one priced pass on its watermark every night. `full_history` skips
    # the door: that dispatch asked for the WHOLE corpus from `DRAIN_BEGINNING`, and rooting
    # it at the watermark would quietly shrink the backfill a human asked for.
    if workspace is None and not full_history:
        seeded = await _plan_backlog_drain(agent, now=datetime.now(UTC))
        if seeded is not None:
            agent = seeded
    # A history drain reads and writes its own resumable pair, never the watermark: the
    # backlog it works through sits behind a watermark that is monotone by contract, so a
    # run that checkpointed into the watermark would be refused by the very clamp that
    # makes the watermark safe, and would re-read its first slice on every dispatch until
    # the worker's soft time limit killed it. A dispatch that finds a pair already set
    # resumes that pair: seeding a drain in flight back to its beginning is the duplicate
    # read of the same slice that this whole mechanism exists to make impossible. And a
    # pair that has committed nothing carries no position to resume from, so the seed is
    # the ABSENCE of a pair and needs no write that could itself be mistaken for progress.
    drain = curation_service.drain_of(agent)
    if full_history and drain is not None:
        logger.info(
            "agent schedule: curator %s resumes the history drain it already has at %s"
            " instead of re-zeroing it",
            agent_id,
            drain[0],
        )
    # STAS-461 fan-out: a planned drain is executed by PARTS, and a bare
    # full-history seed becomes planned the moment it is cut. This dispatch spends no
    # model turn of its own either way — it plans (only a fresh seed needs that),
    # cuts within the planning gate, and hands free open parts to
    # `run_curator_part`; each part's completion re-enters the same coordinator. The
    # drain therefore advances without beat past this one entry, which is what Step
    # 5's "a hand-off inside an already-planned set" means: neither
    # `_chain_permitted` nor the catch-up chain (STAS-450's) is consulted or touched.
    # A legacy cursor with no plan — the pair a raw seed puts on the row — stays on
    # the serial path below, byte for byte: no plan, no parts, no fan-out.
    if workspace is None and (
        curation_service.drain_is_planned(agent)
        or (full_history and drain is None and not (agent.get("drain_cursor") or {}))
    ):
        await agent_service.mark_run(agent_id, metered=metered)
        try:
            if not curation_service.drain_is_planned(agent):
                await _plan_new_drain(agent)
            # Compose before coordinating: this run holds `agent-run:<agent_id>`, the
            # un-partitioned key, which is what makes it the one run allowed to write the
            # shared wiki while parts hold only their own keys. Folding what is ready first
            # also frees the planning gate's room for the cut that follows, so one entry
            # advances the drain at both ends — and the fold repeats while reports remain,
            # because a compose pass prunes a PREFIX and the next prefix only exists once
            # the first one is gone.
            current = await agent_service.get_agent_by_id(agent_id)
            while await _compose_drain_parts(current):
                current = await agent_service.get_agent_by_id(agent_id)
            await _coordinate_drain_parts(current, compose_here=True)
        except Exception as exc:
            await agent_service.mark_run_failed(
                agent_id,
                str(exc),
                metered=metered,
                cost=_failed_cost("personal", exc, time.monotonic() - locked_started),
            )
            raise
        # This branch spends no model turn — it plans, folds and hands free parts off
        # — so it can name its lane and its seconds and nothing else: no grant was
        # priced, nothing was read, and no commit happened here. NULL is what it knows.
        await agent_service.mark_run_succeeded(
            agent_id,
            cost=agent_run_accounts.RunAccount(
                lane="personal", wall_seconds=time.monotonic() - locked_started
            ),
        )
        return
    draining = full_history or drain is not None
    if draining:
        # The pair this run reads and commits. A seeded drain has none yet, and "none yet"
        # means the whole feed: a backfill starts before the first event ever written.
        drain_at, drain_cursor = drain if drain is not None else (None, {})
        agent = {
            **agent,
            "curated_through": drain_at,
            "curated_through_event_id": None,
            "curation_cursor": drain_cursor,
        }
    now = datetime.now(UTC)
    # A personal pass is handed one priced part: the characters its own wall pays for
    # once the wiki writer is paid (STAS-490 priced the fill and the rate, this is the
    # read half of the same wall), cut through the instant `_budget_decision` keeps so the
    # turn and the commit cannot disagree. A draining pass keeps its part budget and its
    # open window, and the scoped lane is priced in its own loop, per batch.
    window = (
        None
        if draining or workspace is not None
        else await curation_service.personal_window(agent, now)
    )
    await agent_service.mark_run(agent_id, metered=metered)
    # One line at each end of a turn. The personal-wiki lane's own body writes no INFO
    # record at all, so a run on that lane produced nothing for its whole duration and
    # a 24-minute backfill read as a stalled one. The lane is named because the two
    # lanes owe different follow-up lines: only the scoped one emits the per-pass
    # drain meter.
    lane = agent_run_accounts.lane_of(workspace=workspace, is_curator=True)
    logger.info(
        "agent schedule: curator %s turn started lane=%s full_history=%s metered=%s",
        agent_id,
        lane,
        full_history,
        metered,
    )
    # Started before the `try`, because the bracket's `wall=` is the whole turn and a
    # raise must not reach for a name it leaves unbound. The run stamp is hoisted for the
    # cut branch's sake: it prices the reading phase of THIS run, and it names that phase
    # by the stamp the run was dispatched under.
    started = time.monotonic()
    # Seconds-resolution stamp so a manual run never shares a session with
    # the beat's minute-stamped run.
    stamp = now.strftime("%Y%m%d%H%M%S")
    # What the account may claim beyond the wall, captured as the run earns it: the
    # grant this pass was priced with, the batch it was actually shown, and whether it
    # reached a commit. The scoped lane learns none of these at this level — its
    # descent prices and checkpoints one window at a time inside its own loop — so its
    # row leaves all three NULL rather than parsing a guess out of a summary string.
    handed = window.budget if window is not None else None
    characters_read: int | None = None
    committed: bool | None = None
    try:
        await _run_turn(agent, stamp, workspace, read, draining, window)
        if workspace is None:
            # The boundary is computed from the position the run ACTUALLY read from,
            # which a drain moved to its own pair: a backfill counts the whole corpus as
            # its backlog, so its overflow boundary sits under the stored cursor and the
            # clamp keeps the cursor where an earlier run left it. The completion write is
            # a compare-and-set on `read`, so an ingest rewind or an overlapping run cannot
            # be written over.
            if draining:
                pass_budget = await curation_service.drain_budget_of(agent)
            elif window is not None:
                pass_budget = window.budget
            else:
                pass_budget = None
            # A draining pass was priced by the drain budget, not by a window it never
            # had, so the grant it reports is that same number and nothing else.
            handed = pass_budget
            through = await curation_service.complete_through(
                UUID(str(agent["user_id"])),
                curation_service.position_of(agent),
                window.until if window is not None else now,
                agent["curator_wiki"],
                agent.get("curator_folder_id"),
                # A drain is bounded to what its own wall can finish, by the same budget
                # its feed was cut by; a personal pass commits through the edge its turn
                # was shown, against the same budget, so the boundary never stands further
                # ahead than the characters the model actually read.
                max_event_chars=pass_budget,
            )
            if draining:
                await _commit_personal_drain(agent, read, drain, through)
            else:
                await agent_service.mark_curated(agent_id, read, through)
                if window is not None:
                    # Measured once, here, and handed to both consumers: the meter line
                    # prints this very float and the calibration row files it. A second
                    # call would be a second meter, and the two could disagree.
                    read_seconds = await sprite_agent_service.read_phase_seconds(agent, stamp)
                    _log_personal_pass(agent_id, through, window, read_seconds)
                    # The batch's own size, never the budget it was priced at: the same
                    # distinction `_log_personal_pass` prints on the line above.
                    characters_read = window.characters
            committed = True
        await agent_service.mark_run_succeeded(
            agent_id,
            cost=agent_run_accounts.RunAccount(
                lane=lane,
                wall_seconds=time.monotonic() - started,
                characters_handed=handed,
                characters_read=characters_read,
                committed=committed,
            ),
        )
        wall = time.monotonic() - started
        logger.info(
            "agent schedule: curator %s turn finished lane=%s wall=%.1fs",
            agent_id,
            lane,
            wall,
        )
        # Filed last, after the watermark and the outcome row are durable: a sample write
        # that failed must not strand a pass whose pages are already written.
        if window is not None:
            await _sample_personal_pass(agent, window, read_seconds)
    except Exception as e:
        if workspace is not None and isinstance(e, sprite_agent_service.TurnInProgress):
            await _skip_busy_curator(
                agent_id,
                metered=metered,
                cost=agent_run_accounts.RunAccount(
                    lane=lane,
                    reason="already_running",
                    wall_seconds=time.monotonic() - started,
                    characters_handed=handed,
                ),
            )
            return
        await agent_service.mark_run_failed(
            agent_id,
            str(e),
            metered=metered,
            cost=_failed_cost(lane, e, time.monotonic() - started, handed),
        )
        if isinstance(e, sprite_agent_service.RunCeilingExceeded):
            if window is not None and not e.by_user:
                # Shielded, because this branch re-raises: an awaited write on a task the
                # wall is abandoning would never reach the pool, and the cut is exactly
                # the outcome whose price has to reach the next grant. The shield covers
                # the measurement as well as the write, so it wraps both in one helper
                # rather than shielding one awaited call and then awaiting the next.
                # A run a human stopped files nothing — its seconds went into a feed it
                # abandoned — but it still reports `failed` and the catch-up below still
                # runs.
                await asyncio.shield(_file_personal_cut(agent, window, stamp))
            # The run's own ceiling ended it, not a broken curator. On the scoped lane
            # each pass it finished is checkpointed and durable, so the unread tail goes
            # to the next catch-up pass while input remains. On the personal
            # lane a cut run committed NOTHING - it has one turn and no mid-run
            # checkpoint - so the chain's progress gate is what stops it there rather
            # than turning a wall into a chain of paid retries. The failure stands: the
            # row still reports `failed` and the task still raises.
            await _dispatch_curator_catchup(
                agent,
                now,
                workspace=workspace,
                after_ceiling=True,
                drained=draining,
            )
        raise
    await _dispatch_curator_catchup(agent, now, workspace=workspace, drained=draining)


async def _run_curator_part(agent_id: UUID, part_id: str, metered: bool) -> None:
    """The body of one part: lock, claim, empty-check, gauge, one digest turn over
    the window, commit, report, hand-off — and not one page of the shared wiki.

    Every refusal prints `drain part=<id> agent=<id> declined guard=<name>` before
    any spend and returns without marking the row: `claim_held` (a live dispatch owns
    the slot), `endpoint_pressure` (the endpoint's gauge is full), `needs_auth` (the
    lane cannot dial), `lane_lock_held` (this part was dispatched twice). None of
    them is the `is busy; skipping` line — that sentence belongs to the un-parted
    curator dispatch and AC (a) is precisely that a part dispatch never lands there.
    """
    from ..services import (
        agent_service,
        curation_service,
        scoped_curation_service,
        sprite_agent_service,
    )

    agent = await agent_service.get_agent_by_id(agent_id)
    workspace = await scoped_curation_service.workspace_for_agent(agent)
    if workspace is not None:
        raise RuntimeError(
            f"curator {agent_id} belongs to the scoped lane, which has no parts: planning "
            "is the personal lane's job"
        )
    pair = curation_service.drain_slot_position(agent, part_id)
    if pair is None:
        logger.info("drain part=%s agent=%s declined guard=slot_absent_or_done", part_id, agent_id)
        return
    read_position, slot_to = pair
    try:
        async with _run_lock(agent, None, part_id=part_id):
            await _run_drain_part(agent, part_id, read_position, slot_to, metered)
    except sprite_agent_service.TurnInProgress:
        logger.info("drain part=%s agent=%s declined guard=lane_lock_held", part_id, agent_id)
    except sprite_agent_service.RunCeilingExceeded:
        # The wall ended a part that had committed nothing yet. The part requeues its OWN
        # slot — claim handed back, cut counted, bounded by MAX_PART_CUT_REQUEUES — instead
        # of handing the lane to the catch-up chain: the cut committed nothing, so the
        # chain's progress gate stops at `guard=no_progress` and the slot would idle until
        # the next coordinator dispatch. The chain is left exactly as it was for the
        # un-parted lane, whose progress gate exists to stop paid retries on a pass that
        # gets nowhere, and a sibling that committed in the same window moved the derived
        # column for itself — this part resumes from its own slot's committed position
        # either way. The re-raise stands: the exception is the worker's record of the cut
        # and `mark_run_failed` has already filed the account.
        await _requeue_cut_part(agent_id, part_id)
        raise


async def _requeue_cut_part(agent_id: UUID, part_id: str) -> None:
    """Give a wall-cut part its own slot back and dispatch it again, or say why not.

    One transaction notes the cut against the slot — clearing the claim and raising the
    cut counter in the same statement — and the dispatch, when allowed, is the same
    unmetered part dispatch the coordinator makes, 15 seconds out like every other
    chain hop. Both outcomes print with the module's `guard=` convention: `part_cut_requeue`
    carries the count and the ceiling, `part_cut_ceiling` says the part genuinely does not
    fit its wall at the current ceiling and the slot waits for a real dispatch — the signal
    nothing reported before this line existed.
    """
    from ..database import get_pool
    from ..services import agent_service

    async with get_pool().acquire() as conn, conn.transaction():
        cuts = await agent_service.note_drain_part_cut(conn, agent_id, part_id)
    if cuts is not None and cuts <= MAX_PART_CUT_REQUEUES:
        logger.info(
            "drain part=%s agent=%s guard=part_cut_requeue cuts=%d ceiling=%d",
            part_id,
            agent_id,
            cuts,
            MAX_PART_CUT_REQUEUES,
        )
        run_curator_part.apply_async(
            args=[str(agent_id), part_id], kwargs={"metered": False}, countdown=15
        )
    else:
        logger.info(
            "drain part=%s agent=%s guard=part_cut_ceiling cuts=%s ceiling=%d",
            part_id,
            agent_id,
            cuts,
            MAX_PART_CUT_REQUEUES,
        )


async def _run_drain_part(agent: dict, part_id: str, read_position, slot_to, metered: bool) -> None:
    """The part's own turn, held inside its own lane lock.

    The slot installs itself into the row's read fields the way the single-pair drain
    installs itself today (`_run_curator_locked`'s override), so the prompt builders
    and the CLI feed see one window's position and never learn what a part is; the
    wall is the row's own `run_wall_seconds`, the same clean exit STAS-477 prices, and
    a cut part leaves its slot open at the committed position with a claim that ages
    out — the next coordinator dispatch resumes it there.
    """
    from ..config import settings
    from ..database import get_pool
    from ..services import (
        agent_run_accounts,
        agent_service,
        curation_service,
        sprite_agent_service,
        user_service,
    )

    agent_id = UUID(str(agent["id"]))
    owner = UUID(str(agent["user_id"]))
    now = datetime.now(UTC)
    async with get_pool().acquire() as conn, conn.transaction():
        claimed = await agent_service.claim_drain_part(
            conn, agent_id, part_id, now=now, claim_seconds=REAP_STRIKE_AGE_SECONDS
        )
    if not claimed:
        logger.info("drain part=%s agent=%s declined guard=claim_held", part_id, agent_id)
        return
    user = await user_service.get_user_by_id(owner)
    if user is None:
        logger.info("drain part=%s agent=%s declined guard=user_gone", part_id, agent_id)
        return
    owner_name = user["display_name"] or user["name"]

    # The window's emptiness is checked before anything is spent, because a planned
    # drain's first windows can sit in history before the first event and a paid turn
    # on a window with no rows is the duplicate spend this whole card refuses.
    window_has_rows = await curation_service.has_changes_since(
        owner,
        owner,
        read_position,
        agent["curator_wiki"],
        agent.get("curator_folder_id"),
        until=slot_to,
    )
    report: str | None = None
    started = time.monotonic()
    gauge_member: tuple[str, UUID, str] | None = None
    charged = False
    # The grant this part is priced with, named outside the `window_has_rows` arm:
    # the failure branch below reads it, and a name a raise could leave unbound is a
    # crash on top of the real crash. An empty window never asks for one, so the arm
    # below is the only place it is read — once, before anything is spent, because
    # the passability probe and the commit after the turn must share the same number.
    pass_budget: int | None = None
    if window_has_rows:
        # The grant is read from the row's own configuration before anything is
        # spent: `curator_calibration.price` answers from the row's stored samples
        # and the row's ceilings — no endpoint knock — which is what lets it stand
        # ahead of the identity and gauge checks. The overrides the turn's `row`
        # carries (curated_through et al) feed none of its inputs, so `agent`
        # prices identically to the old post-turn call.
        try:
            pass_budget = await curation_service.drain_budget_of(agent)
        except Exception:
            # The pricing gate raises here by design, before any spend: a wall that
            # cannot buy the cheapest pass plus its commit is a ceiling problem, not a
            # crash. The claim this dispatch took at the top of the body would
            # otherwise stand for its whole horizon and hold the slot out of the next
            # dispatch — the same stall the `guard=endpoint_pressure` release exists
            # to avoid. Hand the claim back and let the original error reach the
            # worker unchanged; the refusal is the record, not a successful run.
            await _release_part_claim(agent_id, part_id)
            raise
        # The passability probe (STAS-561): a window with events but no part this
        # budget can carry forfeits through its impassable front instant instead of
        # spending a turn on a feed that hands out nothing. The empty-window
        # precedent below is the shape it follows: no turn, no charge, no gauge
        # member, no run-account row.
        front = await curation_service.impassable_front(
            owner,
            read_position,
            slot_to,
            agent["curator_wiki"],
            agent.get("curator_folder_id"),
            pass_budget,
        )
        if front is not None:
            logger.warning(
                "drain part=%s agent=%s guard=impassable_front_forfeit front=%s "
                "events=%d chars=%d budget=%d",
                part_id,
                agent_id,
                front.boundary.isoformat(),
                front.events,
                front.chars,
                pass_budget,
            )
            # The fixed server-authored report lands BEFORE any stamp that could
            # make the slot `done`, so compose/fold never meets a report-less done
            # part — no new branch in `drain_composable_parts` or the fold.
            await _write_part_report_page(
                owner,
                part_id,
                f"Forfeited unread: the window's front instant "
                f"{front.boundary.isoformat()} carries {front.events} events and "
                f"{front.chars} characters, over the {pass_budget}-character "
                "budget one pass can carry. The slot advanced through that "
                "instant with no model turn.",
            )
            async with get_pool().acquire() as conn, conn.transaction():
                await agent_service.advance_drain(
                    conn,
                    agent_id,
                    read_position.at,
                    (agent["drain_cursor"]["parts"][part_id].get("cursor") or {}),
                    front.boundary,
                    {},
                    part_id=part_id,
                )
                if front.boundary >= slot_to:
                    await agent_service.mark_drain_part_done(conn, agent_id, part_id)
            # Re-coordinate either way: a forfeit that did not reach its `to`
            # leaves the slot open at the committed instant, and the next dispatch
            # resumes inside its own window — that is how a multi-instant window
            # drains at one instant per unmetered dispatch.
            await _coordinate_drain_parts(await agent_service.get_agent_by_id(agent_id))
            return
        identity = await _part_endpoint_identity(agent)
        if identity is None:
            logger.info(
                "drain part=%s agent=%s declined guard=needs_auth pinned=%s",
                part_id,
                agent_id,
                agent.get("credential_id") or "unpinned",
            )
            await _release_part_claim(agent_id, part_id)
            return
        admitted, gauge_size = await _part_gauge_admit(identity, agent_id, part_id)
        if not admitted:
            logger.info(
                "drain part=%s agent=%s declined guard=endpoint_pressure gauge=%s limit=%s "
                "pinned=%s",
                part_id,
                agent_id,
                gauge_size,
                settings.CURATOR_DRAIN_MAX_CONCURRENT_TURNS,
                agent.get("credential_id") or "unpinned",
            )
            # The claim came back with the refusal: a part that spent nothing owns no slot,
            # and holding one to the end of its horizon would turn one full gauge into a
            # stall, which is the opposite of what a bound on pressure is for.
            await _release_part_claim(agent_id, part_id)
            return
        gauge_member = (identity, agent_id, part_id)
        logger.info(
            "drain part=%s agent=%s dialing endpoint=%s pinned=%s",
            part_id,
            agent_id,
            identity,
            agent.get("credential_id") or "unpinned",
        )
    # `mark_run` promises every path after `started` resolves the outcome, and this
    # body keeps that promise the same way the un-parted run does: the charge, the
    # turn, the commit, and the no-forward guard all live inside one try, so a cut
    # part, a refused commit, and a crashed report each resolve the row as `failed`
    # before they re-raise. The part that never charged (declined before the gauge,
    # or an empty window needing no turn) leaves the row's triple untouched.
    try:
        if window_has_rows:
            # The metering stamp; its return is the month's worked count, which no
            # part-path gate reads (the allowance question was answered before
            # dispatch). The row's fields are read from the pre-charge snapshot this
            # body was handed — `mark_run` moves only the run-count trio.
            await agent_service.mark_run(agent_id, metered=metered)
            charged = True
            row = {
                **agent,
                "curated_through": read_position.at,
                "curated_through_event_id": None,
                "curation_cursor": (agent["drain_cursor"]["parts"][part_id].get("cursor") or {}),
            }
            wall = agent_service.run_wall_seconds(row)
            try:
                report = await _part_digest_turn(row, owner_name, part_id, slot_to, wall)
            except sprite_agent_service.RunCeilingExceeded as exc:
                # The cut arrived as the cause the un-parted run already speaks: name
                # the part and its fate, because the slot is what a reader must find.
                # The cause's own attribution carries over — a part cut by the row's wall
                # stays a wall cut, and a part whose turn a user stopped stays a stop.
                raise sprite_agent_service.RunCeilingExceeded(
                    f"drain part {part_id} was cut inside the row's run wall of {wall}s ({exc}); "
                    "the slot stays open at its committed position for the next dispatch",
                    by_user=exc.by_user,
                ) from exc
            through = await curation_service.complete_through(
                owner,
                curation_service.position_of(row),
                slot_to,
                agent["curator_wiki"],
                agent.get("curator_folder_id"),
                max_event_chars=pass_budget,
            )
        else:
            # An empty window earns its edge without a model turn: the rows are not
            # there, so the boundary the pass would have read to is the window's own `to`.
            through = curation_service.Position(at=slot_to)
        if through.at is None or (read_position.at is not None and through.at <= read_position.at):
            raise RuntimeError(
                f"curator {agent_id} drain part {part_id} committed no forward position: the "
                "window "
                f"({read_position.at}, {slot_to}] offered the pass no boundary to advance to, "
                "and a slot that cannot move is not a slot that finished"
            )
        async with get_pool().acquire() as conn, conn.transaction():
            await agent_service.advance_drain(
                conn,
                agent_id,
                read_position.at,
                (agent["drain_cursor"]["parts"][part_id].get("cursor") or {}),
                through.at,
                {},
                part_id=part_id,
            )
    except Exception as exc:
        if charged:
            await agent_service.mark_run_failed(
                agent_id,
                str(exc),
                metered=metered,
                cost=_failed_cost("part", exc, time.monotonic() - started, pass_budget),
            )
        raise
    finally:
        if gauge_member is not None:
            await _part_gauge_release(*gauge_member)
    if charged:
        # The part resolves its own stamp — each part spends its own paid turn, and
        # `mark_run`'s promise runs through here: `last_run_*` ends naming THIS
        # dispatch, the most recently resolved one (a known limit, not a silent one).
        # `characters_read` stays NULL: this lane never counted what it was shown, as
        # its own meter line says by printing the report's length and not a read count.
        await agent_service.mark_run_succeeded(
            agent_id,
            cost=agent_run_accounts.RunAccount(
                lane="part",
                wall_seconds=time.monotonic() - started,
                characters_handed=pass_budget,
                committed=through.at >= slot_to,
            ),
        )
    logger.info(
        "drain part=%s agent=%s committed_through=%s characters=%s wall=%.1fs",
        part_id,
        agent_id,
        through.at.isoformat(),
        len(report) if report is not None else 0,
        time.monotonic() - started,
    )
    if through.at >= slot_to:
        await _write_part_report_page(
            owner, part_id, report if report is not None else "No events in this window."
        )
        async with get_pool().acquire() as conn, conn.transaction():
            await agent_service.mark_drain_part_done(conn, agent_id, part_id)
    await _coordinate_drain_parts(await agent_service.get_agent_by_id(agent_id))


async def _part_digest_turn(
    row: dict, owner_name: str, part_id: str, slot_to: datetime, wall: int
) -> str:
    """The part's one model turn: the digest phase over its closed window under the
    row's wall, on the cooperative pattern STAS-456 landed for the personal run — the
    part's run is one turn, so that turn carries the whole wall. A cut raises
    `RunCeilingExceeded`: a part that never finished reading reaches no commit.

    A part emits no `turn started` / `turn finished` bracket — those lines are the
    un-parted run's shape, and `_turn_bracket` counts them. The `run_stamp` slot of
    the digest session id is filled with the part id, which is what keeps two parts of
    one curator in two sessions instead of pulling each other's session apart."""
    from ..services import sprite_agent_service

    return await sprite_agent_service.run_digest_turn_under_wall(
        row, part_id, owner_name, slot_to.isoformat(), wall
    )


async def _part_endpoint_identity(agent: dict) -> str | None:
    """The endpoint the part's digest turn will dial, as the gauge's identity.

    `RunAuth.endpoint` is written only by `_local_auth`, so an endpoint names one
    customer-funded box and its absence means a harness the platform funds — the
    same bijection the metered answer rests on. For the funded case the harness name
    is the identity, because that is what shares the rate limit. None means the lane
    cannot dial at all (needs-auth), which the caller declines without spending.
    """
    from ..services import agent_auth, sprite_agent_service

    prefer, model_id, credential_id = sprite_agent_service.digest_turn_model(agent)
    try:
        auth = await agent_auth.resolve(
            UUID(str(agent["user_id"])),
            prefer_provider=prefer,
            credential_id=credential_id,
            model_id=model_id,
        )
    except (agent_auth.NeedsAuth, agent_auth.ProviderNotConfigured):
        return None
    if auth.endpoint is not None:
        return auth.endpoint
    return f"harness:{getattr(auth.harness, 'name', auth.harness)}"


async def _part_gauge_admit(identity: str, agent_id: UUID, part_id: str) -> tuple[bool, int]:
    """Add this part to the endpoint's live-turn gauge if there is room, answering
    (admitted, size at the check).

    The gauge is a Redis sorted set whose members are `agent:part` keyed by the epoch
    their claim ages out at — the same `REAP_STRIKE_AGE_SECONDS` the lane TTL and the
    slot's `claim_expires_at` carry — so a dead worker's member ages out with its
    claim and the gauge needs no sweeper of its own (and on a copy without beat,
    could not have one). The size is read AFTER pruning expired members, before any
    model turn starts, so a full gauge declines a part while it is still free of
    charge. The count is drain part turns and compose turns on that endpoint, not
    every turn the platform spends there — the bound's honest limit.
    """
    from ..config import settings
    from ..services import sprite_agent_service

    limit = settings.CURATOR_DRAIN_MAX_CONCURRENT_TURNS
    redis = sprite_agent_service._get_redis()
    key = f"drain-turns:{identity}"
    horizon = time.time() + REAP_STRIKE_AGE_SECONDS
    await redis.zremrangebyscore(key, 0, time.time())
    size = int(await redis.zcard(key))
    if size >= limit:
        return False, size
    await redis.zadd(key, {f"{agent_id}:{part_id}": horizon})
    return True, size + 1


async def _release_part_claim(agent_id: UUID, part_id: str) -> None:
    """Hand back the slot claim this dispatch took and will not spend."""
    from ..database import get_pool
    from ..services import agent_service

    async with get_pool().acquire() as conn, conn.transaction():
        await agent_service.release_drain_part_claim(conn, agent_id, part_id)


async def _part_gauge_release(identity: str, agent_id: UUID, part_id: str) -> None:
    from ..services import sprite_agent_service

    await sprite_agent_service._get_redis().zrem(f"drain-turns:{identity}", f"{agent_id}:{part_id}")


# The compose pass shares the endpoint gauge with the parts, under a member no part id
# can collide with — the bound is on turns dialling one endpoint, and a compose pass
# dials it exactly as a part does.
_COMPOSE_GAUGE_MEMBER = "compose"


def _part_report_name(part_id: str) -> str:
    """The one page name a part's report lives on, derived in code from the part id."""
    return f"drain-report-{part_id}"


async def _read_part_report(owner: UUID, part_id: str) -> str | None:
    """Read back one part's report by its exact page name, or None while it has none.

    The page is the compose pass's only source for a part's work: the slot says `done`
    and the page holds the report, which is why the write happens BEFORE the slot is
    marked done. Looking the page up by name rather than by id is what makes a report
    findable without a second index — and `deleted_at IS NULL` means a page the user
    cleared out reads as absent, which the compose pass refuses loudly rather than folding
    an empty window into the wiki as if it had been reported.
    """
    from ..database import get_pool
    from ..services import files_tree_service

    folder = await files_tree_service.get_or_create_memory_folder(owner, owner)
    row = await get_pool().fetchval(
        "SELECT content_markdown FROM pages "
        "WHERE owner_user_id = $1 AND folder_id = $2 AND name = $3 AND deleted_at IS NULL",
        owner,
        folder["id"],
        _part_report_name(part_id),
    )
    return row


async def _compose_drain_parts(agent: dict) -> bool:
    """Fold the composable prefix of a planned drain's reports into the shared wiki.

    This is the drain's only shared-wiki writer, and the lock proves it: the pass runs
    inside `_run_curator_locked`'s planned branch, which holds `agent-run:<agent_id>` —
    the un-partitioned key — while every part holds only its `:drain-part:<id>` key and
    writes no shared page at all. Composing here rather than in a pass of its own is what
    stops two compose passes existing: `part:` and `compose:` are different lock names for
    one writer only if the writer is the run whose lock already excludes the writers.

    The reports are read back by their exact page names in ascending `part_id` order — the
    order that makes the wiki's content a function of the report set plus part order
    instead of of who finished first — and handed to the run's existing writer turn, which
    is the SAME turn a two-phase personal run writes from, so the compose pass inherits its
    wall, its prompt, and its wiki rules rather than restating them.

    Returns whether anything was composed; a pass that composes nothing must prune nothing.
    """
    from ..config import settings
    from ..database import get_pool
    from ..services import curation_service, sprite_agent_service

    agent_id = UUID(str(agent["id"]))
    owner = UUID(str(agent["user_id"]))
    cursor = agent.get("drain_cursor") or {}
    parts = cursor.get("parts") or {}
    ready = curation_service.drain_composable_parts(cursor)
    if not ready:
        return False

    # STAS-560: fold only as many of the composable prefix as the assembled extract
    # set fits under the declared ceiling — the assembled reports ride into the
    # writer turn's argv as ONE element, and the kernel refuses a single argv string
    # at or over 131072 bytes (MAX_ARG_STRLEN). The fold loop in `_run_curator_locked`
    # repeats until the prefix is exhausted, and each pass prunes only what it folded:
    # no report is dropped, and no pass's argv crosses the limit. The first report
    # joins unconditionally — a single report over the ceiling is a content pathology
    # the harness guard names, not a batch to truncate.
    ceiling = settings.CURATOR_MAX_COMPOSE_EXTRACT_BYTES
    reports: list[tuple[str, str]] = []
    folded_bytes = 0
    for part_id in ready:
        report = await _read_part_report(owner, part_id)
        if report is None:
            raise RuntimeError(
                f"curator {agent_id} drain part {part_id} is `done` with no report page to "
                "fold. A slot is marked done only after its page is written, so this pair of "
                "facts contradicts and the window cannot be composed from nothing."
            )
        chunk_bytes = len(f"### Part {part_id}\n\n{report}".encode()) + 2
        if reports and folded_bytes + chunk_bytes > ceiling:
            break
        reports.append((part_id, report))
        folded_bytes += chunk_bytes
    if len(reports) < len(ready):
        # Named out loud in the 556 pattern: the ceiling is the number that stopped
        # the fold, and the count left standing is what the next pass picks up.
        logger.info(
            "curator compose batched: agent=%s composable=%s folded=%s ceiling_bytes=%s "
            "folded_bytes=%s",
            agent_id,
            len(ready),
            len(reports),
            ceiling,
            folded_bytes,
        )
    # The composed span the writer is told about: the oldest folded part's `from` and
    # the newest composed `through`. The prompt's window words and the CLI command are
    # built from these two, so the writer can open raw material only inside the span
    # it is folding.
    span_start = curation_service.slot_instant(parts[reports[0][0]], "from")
    edge = curation_service.slot_instant(parts[reports[-1][0]], "through")
    assembled = "\n\n".join(
        [f"{len(reports)} drain part report(s), oldest window first."]
        + [f"### Part {part_id}\n\n{report}" for part_id, report in reports]
    )

    identity = await _part_endpoint_identity(agent)
    if identity is None:
        logger.info(
            "drain compose agent=%s declined parts=%s guard=needs_auth", agent_id, len(ready)
        )
        return False
    admitted, gauge_size = await _part_gauge_admit(identity, agent_id, _COMPOSE_GAUGE_MEMBER)
    if not admitted:
        logger.info(
            "drain compose agent=%s declined parts=%s guard=endpoint_pressure gauge=%s limit=%s "
            "pinned=%s",
            agent_id,
            len(ready),
            gauge_size,
            settings.CURATOR_DRAIN_MAX_CONCURRENT_TURNS,
            agent.get("credential_id") or "unpinned",
        )
        return False

    # The row the writer turn sees: its `since` is the composed span's opening and its
    # cursor is empty, because the reports — not the feed — are its work set. This pass
    # writes no position of its own: the prune below is the only forward move, and it
    # fences on the drain pair as the row holds it when the prune runs, not on this read.
    row = {
        **agent,
        "curated_through": span_start,
        "curated_through_event_id": None,
        "curation_cursor": {},
    }
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    started = time.monotonic()
    try:
        await sprite_agent_service.run_scheduled(
            row,
            stamp,
            curation_service.Position(at=span_start),
            draining=True,
            until=edge.isoformat(),
            reports=assembled,
        )
    finally:
        await _part_gauge_release(identity, agent_id, _COMPOSE_GAUGE_MEMBER)
    logger.info(
        "drain compose agent=%s parts=%s..%s folded=%s through=%s wall=%.1fs",
        agent_id,
        reports[0][0],
        reports[-1][0],
        len(reports),
        edge.isoformat(),
        time.monotonic() - started,
    )
    async with get_pool().acquire() as conn, conn.transaction():
        composed = {
            part_id: curation_service.slot_instant(parts[part_id], "through")
            for part_id, _report in reports
        }
        retired = await _commit_composition(conn, agent, composed)
    if retired:
        logger.info("drain compose agent=%s retired through=%s", agent_id, edge.isoformat())
    return True


async def _commit_composition(conn, agent: dict, composed: dict[str, datetime]) -> bool:
    """Prune the composed slots, and retire the drain if it has now nothing to drain.

    One transaction, because the pruned slots and the instant the row now shows are one
    fact: `drain_through` is DERIVED from what is un-composed, so writing the prune in one
    statement and the derived instant in another would leave a window where the column
    still names a pruned slot's position — the NULL-shaped gap AC (a) is about, in a
    different dress.

    The row is locked here and each composed slot is re-checked before it is pruned, because
    a compose pass reads its reports while parts keep committing: the pass composed the
    edges it was handed, and a slot that no longer carries `done` at that edge describes a
    window the report does not. That raises rather than pruning the wrong window; a slot
    that moved is a different slot's business, and the pass that owns it commits it.

    Retirement is the drain's own condition, asked at the newest composed edge rather than
    at the column: no slot left un-composed, the edge at or past the plan's target, and
    nothing pending AT that edge. Rows that arrived past the target are not a reason to
    retire and not a reason to stop — the coordinator cuts one more part for them.
    """
    from ..services import agent_service, curation_service

    agent_id = UUID(str(agent["id"]))
    stored_row = await conn.fetchrow(
        "SELECT drain_through, drain_cursor FROM agents WHERE id = $1 FOR UPDATE", agent_id
    )
    stored_cursor = stored_row["drain_cursor"] or {}
    for part_id, composed_edge in composed.items():
        slot = (stored_cursor.get("parts") or {}).get(part_id) or {}
        if (
            slot.get("state") != "done"
            or curation_service.slot_instant(slot, "through") != composed_edge
        ):
            raise RuntimeError(
                f"curator {agent_id} drain part {part_id} moved out from under the pass that "
                f"composed its report (state={slot.get('state')!r}, "
                f"edge={curation_service.slot_instant(slot, 'through')}): a report folded must "
                "describe the window its slot names"
            )
    edge = max(composed.values())
    derived, new_cursor = await agent_service.compose_drain(
        conn, agent_id, sorted(composed), stored_row["drain_through"], stored_cursor
    )
    if curation_service.drain_parts_of(
        {**agent, "drain_through": derived, "drain_cursor": new_cursor}
    ):
        # Slots still stand un-composed — open, or `done` behind an open one. The drain is
        # not finished and the column now names the oldest of them, which is the truth.
        return False
    # A plan carries its instants as text exactly as a slot does, so one parser serves both.
    target = curation_service.slot_instant(new_cursor.get("plan") or {}, "target")
    if target is None or edge < target:
        return False
    # Asked of the row AS THE EDGE, not as the column: a row stored at the oldest
    # un-composed slot answers "pending" about material this very pass already folded.
    at_edge = {**agent, "drain_through": edge, "drain_cursor": {}}
    if await _pending_input(at_edge, None):
        return False
    stored = await conn.fetchrow(
        "SELECT curated_through, curated_through_event_id FROM agents WHERE id = $1", agent_id
    )
    await agent_service.finish_drain(
        conn,
        agent_id,
        derived,
        new_cursor,
        curation_service.position_of(stored),
        curation_service.Position(at=edge),
    )
    return True


async def _coordinate_drain_parts(agent: dict, *, compose_here: bool = False) -> None:
    """The coordinator's turn: cut the windows the planning gate allows, dispatch the
    open parts whose lock is free, and never let beat own the pipeline.

    The cut runs through `cut_drain_windows`, which re-runs the pure cut against the
    locked row and stages it in the same transaction, because dispatching ids no row
    carries would be a queue believing in work the drain never promised. The gate is
    `2 x CURATOR_DRAIN_MAX_CONCURRENT_TURNS` open parts — claims exist only where a
    worker could soon run them — and cutting chases the last seam at or before `now`,
    because rows keep arriving past a plan's seed-time target and retirement re-asks at
    the live edge.

    Part whose slot carries a live claim is NOT dispatched: the live claim is the
    row's own answer to "does a dispatch own this part", and consulting a second
    Redis key for the same question would keep two oracles in sync by hope. A racing
    second dispatch onto a free-looking slot is fenced anyway by the body's lane lock
    and its claim, which refuse it with `guard=claim_held`. A coordinator that
    dispatches nothing while parts stand claimed is the pipeline waiting on workers,
    which is normal; a coordinator that finds no open part at all has reports waiting to
    be folded, and dispatches the ordinary run that folds them — see this function's tail.
    """
    from ..config import settings
    from ..database import get_pool
    from ..services import agent_service, curation_service

    agent_id = UUID(str(agent["id"]))
    cursor = agent.get("drain_cursor") or {}
    if not curation_service.drain_is_planned(agent):
        # No plan, no parts to coordinate. The cleared pair a retired drain leaves is not an
        # invitation to cut a fresh plan out of the watermark — that would drain again the
        # past the compose pass has just handed to the watermark.
        return
    part_hours = (cursor.get("plan") or {}).get("part_hours") or settings.CURATOR_DRAIN_PART_HOURS
    # The plan chases the last SEAM at or before now, never the clock itself: a window is
    # never clamped to a live instant, because the next pass would open its window FROM
    # that mid-second seam and reach for a part id the slot beside it already spent.
    # The anchor comes from the row this pass loaded rather than from the locked one, and
    # that can only move the floor earlier — cutting fewer windows, never one that
    # overlaps a slot the drain already committed.
    anchor = curation_service.drain_frontier(cursor, agent.get("drain_through"))
    target = curation_service.drain_seam_target(anchor, part_hours, datetime.now(UTC))
    async with get_pool().acquire() as conn, conn.transaction():
        await agent_service.cut_drain_windows(
            conn,
            agent_id,
            part_hours=part_hours,
            target=target,
            max_open=2 * settings.CURATOR_DRAIN_MAX_CONCURRENT_TURNS,
        )
    current = await agent_service.get_agent_by_id(agent_id)
    parts = curation_service.drain_parts_of(current) or {}
    now = datetime.now(UTC)
    open_ids = [part_id for part_id, slot in sorted(parts.items()) if slot.get("state") == "open"]
    dispatched = 0
    for part_id in open_ids:
        expires = parts[part_id].get("claim_expires_at")
        if expires is not None:
            deadline = datetime.fromisoformat(expires) if isinstance(expires, str) else expires
            if deadline > now:
                continue
        run_curator_part.apply_async(args=[str(agent_id), part_id], kwargs={"metered": False})
        dispatched += 1
    # The fold is asked about the map as it stands NOW, independent of whether parts are
    # still running: reports waiting now are history the wiki does not have yet, and the
    # compose pass and a part do not contend for one lock — the fold takes the
    # un-partitioned key, a part takes only its own. Making the fold wait for the last part
    # would hold every composed-but-unfolded window open across the whole drain.
    composable = curation_service.drain_composable_parts(current.get("drain_cursor") or {})
    if composable and not compose_here:
        # A compose pass IS an ordinary curator run with no part id, which is what gets
        # dispatched here. An ordinary run is the one dispatch that takes
        # `agent-run:<agent_id>`, the lock that excludes every other writer of the shared
        # wiki; routing this work through `run_curator_part` would put a wiki writer behind
        # a part key and let a second part run beside it. The ordinary run's own branch
        # composes, then re-enters this coordinator.
        run_curator_now.apply_async(args=[str(agent_id)], kwargs={"metered": False})
        logger.info(
            "drain coordinator agent=%s compose_dispatched=%s..%s open=%s dispatched=%s",
            agent_id,
            composable[0],
            composable[-1],
            len(open_ids),
            dispatched,
        )
    elif composable:
        # The caller IS the ordinary run holding the un-partitioned lock, and it folded
        # what it could a moment ago: a report waiting now waits on an endpoint that was
        # full or undialable, not on a missing dispatch. A second ordinary run would only
        # decline on this same lock.
        logger.info(
            "drain coordinator agent=%s guard=compose_declined parts=%s..%s open=%s dispatched=%s",
            agent_id,
            composable[0],
            composable[-1],
            len(open_ids),
            dispatched,
        )
    elif not open_ids:
        # A plan standing over an empty parts map with nothing to fold: every report is
        # folded and every slot pruned, so what remains is the retirement ask, which the
        # pass that pruned makes inside its own transaction. Nothing here may cut or
        # dispatch against it.
        logger.info(
            "drain coordinator agent=%s guard=awaiting_retirement open=0 parts=%s dispatched=%s",
            agent_id,
            len(parts),
            dispatched,
        )


async def _plan_new_drain(
    agent: dict, *, floor: datetime | None = None, target: datetime | None = None
) -> list[str]:
    """Cut the FIRST windows of a fresh drain, rooted wherever this seed says to root.

    Two seeds share one function because they are one decision asked twice: what a drain
    starts FROM, and what it is planned UP TO.

    `floor` is the instant the row's pair is seeded at. `None` — the answer a full-history
    backfill gives — leaves the pair alone, which reads as `DRAIN_BEGINNING`: the whole
    corpus is the backlog, and the first window spans the empty head from the sentinel to
    `target` (see `cut_drain_part`'s sentinel arm). A named floor is written as the raw
    pair through `agent_service.advance_drain` before the cut, in the SAME transaction, so
    a lane never carries a plan whose starting instant is not on its row. That call is the
    only lawful way to give an unplanned row a starting instant: its unplanned arm fences on
    `stored_at == read_at` (both None here) and derives nothing, and its planned arm refuses
    this write outright — which is what makes the pair a seed rather than a claim of
    progress. `cut_drain_windows` then re-reads the locked row in that same transaction, so
    the first window opens FROM the floor rather than from the sentinel.

    `target` is the seam the plan is cut up to. `None` looks up the corpus's first event, so
    a corpus-covering drain's first window means something instead of opening the planning
    gate's whole allowance of empty year-1900s windows. A caller that already named a floor
    names its own seam, because `drain_seam_target` anchors the grid on that floor and every
    later seam stays on it.

    Returns the part ids this call cut, so the caller's log line can name them.
    """
    from ..config import settings
    from ..database import get_pool
    from ..services import agent_service
    from ..services.curation_service import DRAIN_BEGINNING

    agent_id = UUID(str(agent["id"]))
    owner = UUID(str(agent["user_id"]))
    if target is None:
        first_event = await get_pool().fetchval(
            "SELECT min(created_at) FROM history_events WHERE owner_user_id = $1", owner
        )
        # A corpus minimum behind the sentinel (a client's absurd `created_at`) would put
        # the first target before the first `from` and plan nothing at all; clamping keeps
        # the plan alive, and `DRAIN_BEGINNING`'s own docstring names the rows it cannot
        # reach.
        target = first_event if first_event is not None else datetime.now(UTC)
        if target <= DRAIN_BEGINNING:
            target = DRAIN_BEGINNING + timedelta(microseconds=1)
    async with get_pool().acquire() as conn, conn.transaction():
        if floor is not None:
            await agent_service.advance_drain(conn, agent_id, None, {}, floor, {})
        return await agent_service.cut_drain_windows(
            conn,
            agent_id,
            part_hours=settings.CURATOR_DRAIN_PART_HOURS,
            target=target,
            max_open=2 * settings.CURATOR_DRAIN_MAX_CONCURRENT_TURNS,
        )


async def _plan_backlog_drain(agent: dict, *, now: datetime) -> dict | None:
    """Seed a forward drain on a personal lane that is more than one window behind.

    This is the trigger these lanes never had. The personal lane's only other seeder is the
    planned branch of `_run_curator_locked`, whose gate is `full_history or already planned`,
    and `full_history` is set in exactly one place in the codebase — the developer backfill
    route (`routers/developer.py`). A lane nobody buttoned therefore kept its watermark and
    asked no backlog question at all, however long it waited; `plan_descent`, the other
    seeder, is reached only from `scoped_curation_service.run` and so serves the scoped lane.
    Every scheduled personal dispatch reaches this function, which is what makes the beat's
    own tick able to start a drain it did not order.

    The door asks one measured question, the personal reading of `plan_descent`'s door: is
    this lane's OLDEST UN-CURATED feed event at or below `now - CURATOR_DRAIN_PART_HOURS`?
    No new knob: it borrows the window width the plan itself is cut at. Asking "is anything
    older than one window" instead would be true forever — every curated row stays older
    than one window — so the door reads un-curated material only, and the value it reads is
    the same feed the curator would read, folder and all, through `oldest_un_read`.

    A lane the door declines says so in the open, naming the instant it measured and the
    threshold it failed: a lane that stays on the plain watermark path must be readable as
    that decision rather than as a stall. Both answers carry the numbers a reader needs.

    It asks nothing, and prints nothing, when the row already carries a drain pair or a
    cursor (the drain that exists owns its own seams; this function would only re-seed it)
    or when the lane is switched off, or when it has no watermark at all: a forward drain is
    rooted AT the watermark, and a lane that never ran has none to root in — the first-day
    tick and the developer backfill own that case, and their seeds start from
    `DRAIN_BEGINNING`, which is the honest shape for a corpus nothing has read. Returns the
    row as it stands after this call wrote, and None when it wrote nothing.
    """
    from ..config import settings
    from ..services import agent_service, curation_service

    agent_id = UUID(str(agent["id"]))
    if agent["run_mode"] != "scheduled":
        return None
    if curation_service.drain_of(agent) is not None or (agent.get("drain_cursor") or {}):
        return None
    watermark = curation_service.position_of(agent)
    if watermark.at is None:
        logger.info(
            "agent schedule: curator %s asked no backlog drain guard=no_watermark: a forward"
            " drain is rooted at its own watermark and this lane has never written one",
            agent_id,
        )
        return None
    part_hours = settings.CURATOR_DRAIN_PART_HOURS
    threshold = now - timedelta(hours=part_hours)
    owner = UUID(str(agent["user_id"]))
    oldest = await curation_service.oldest_un_read(
        owner, agent["curator_wiki"], watermark, agent.get("curator_folder_id")
    )
    if oldest is None or oldest > threshold:
        logger.info(
            "agent schedule: curator %s left its backlog on the watermark"
            " guard=backlog_within_window oldest=%s threshold=%s window_hours=%s",
            agent_id,
            oldest,
            threshold,
            part_hours,
        )
        return None
    target = curation_service.drain_seam_target(watermark.at, part_hours, now)
    cut = await _plan_new_drain(agent, floor=watermark.at, target=target)
    logger.info(
        "agent schedule: curator %s seeded a backlog drain floor=%s target=%s window_hours=%s"
        " oldest=%s windows=%s: a forward drain reads from the watermark and commits per window",
        agent_id,
        watermark.at,
        target,
        part_hours,
        oldest,
        len(cut),
    )
    return await agent_service.get_agent_by_id(agent_id)


async def _write_part_report_page(owner: UUID, part_id: str, report: str) -> None:
    """Write the part's report to its one page — a server write, never the model's.

    The page's name is derived from the `part_id` in code (never chosen by the model,
    never `create_page_unique`, whose whole job is minting the twin this rule
    forbids), inside the curator owner's own Memory folder named in code. Destination
    and writer are 1:1 — one part, one page — so no two concurrent parts can name the
    same page even mid-fan-out. A re-run of the part updates the page it already made
    rather than duplicating it; a resumed part APPENDS, so a window earned over two
    dispatches keeps both dispatches' knowledge on the one page its compose read
    expects.

    The write runs inside a `page_actor` scope declaring `PageActor.system` — named
    `curator-drain-part`, with the part id carried in the page NAME — because
    `_log_page_edit` calls `current_actor()` and raises on a missing actor, and a NULL
    `session_id` is exactly what `PageActor.system` constructs: the operator's probe
    of `page_edits.agent_name` finds these writes, and the
    `session_id like 'agent-curate-%'` probe does not, which is the claim Step 7
    repairs in `docs/page-provenance.md` rather than one this card leaves silently
    false.
    """
    from ..database import get_pool
    from ..services import files_tree_service
    from ..services.page_actor import PageActor, page_actor

    page_name = _part_report_name(part_id)
    body = f"# Drain report {part_id}\n\n{report}\n"
    async with page_actor(PageActor.system("curator-drain-part")):
        folder = await files_tree_service.get_or_create_memory_folder(owner, owner)
        existing = await get_pool().fetchrow(
            "SELECT id, content_markdown, content_hash FROM pages "
            "WHERE owner_user_id = $1 AND folder_id = $2 AND name = $3 AND deleted_at IS NULL",
            owner,
            folder["id"],
            page_name,
        )
        if existing is None:
            await files_tree_service.create_page(
                owner, page_name, owner, folder_id=folder["id"], content=body
            )
        else:
            await files_tree_service.update_page(
                existing["id"],
                owner,
                owner,
                content=f"{existing['content_markdown']}\n\n{body}"
                if existing["content_markdown"]
                else body,
                expected_content_hash=existing["content_hash"],
                edit_op="drain-part-report",
            )


async def _skip_busy_curator(
    agent_id: UUID, *, metered: bool, cost: agent_run_accounts.RunAccount
) -> None:
    """The active run owns the shared outcome; refund only this skipped charge.

    The account is filed beside the refund rather than through the `agents` row
    because the row is the run in flight's to resolve: this dispatch owns its own
    cost line and nothing else, which is what lets a declined tick be counted
    without rewriting the outcome of a run that is still writing pages.
    """
    from ..services import agent_run_accounts, agent_service

    if metered:
        await agent_service.refund_run(agent_id)
    logger.info(
        "agent schedule: curator %s is already running; skipping overlapping pass", agent_id
    )
    await agent_run_accounts.record(agent_id, "skipped", cost)


def _failed_cost(
    lane: str,
    exc: BaseException,
    seconds: float,
    characters_handed: int | None = None,
) -> agent_run_accounts.RunAccount:
    """The account for a run that died, naming the cause class the row cannot hold.

    `agents.last_run_error` keeps the human sentence; this names which of the two
    ceiling outcomes it was. `RunCeilingExceeded` carries both a wall cut and an
    operator stop, and only the cut is a `cut`: the seconds a human abandoned are
    not the seconds the wall took. One spelling of that branch, because four
    resolve sites need the same answer and a `by_user` test written three ways is
    three chances to get one wrong.

    `characters_handed` travels because a cut pass is the one failure that knows
    exactly what it was offered and finished nothing of it; a site that never got a
    grant leaves it NULL.
    """
    from ..services import agent_run_accounts, sprite_agent_service

    ceiling = isinstance(exc, sprite_agent_service.RunCeilingExceeded)
    cut = ceiling and not exc.by_user
    reason = "ceiling" if cut else "stopped" if ceiling else "error"
    return agent_run_accounts.RunAccount(
        lane=lane,
        reason=reason,
        wall_seconds=seconds,
        characters_handed=characters_handed,
        cut=cut,
        # NULL, not False: this branch prices a run that died, and a drain's cut
        # leaves the passes it already checkpointed standing. Whether anything
        # committed is a question the failure path cannot answer, and a `False`
        # here would be an invented fact that no aggregation can undo.
        committed=None,
    )


_WORKSPACE_UNSET = object()


async def _chain_permitted(agent: dict, workspace) -> bool:
    """May this curator's chain continue to another pass, and one line saying why not.

    Permission is the COST of the next pass, not the plan of its owner. What the free
    monthly allowance rations is platform tokens, and `require_run_auth` is the single
    source of truth for whether this lane spends any: a chained pass on an endpoint the
    customer pays for themselves costs the platform nothing, so a `plan='free'` account
    draining months of history gets its chain, while a lane that does spend platform
    tokens stays unchained unless its owner genuinely has an unlimited plan. Which is why
    no lane test stands here: the metered answer is the whole predicate, and a check on
    `workspace is None` would be a second, dumber answer to the same question — the one
    that denied a founder account the only drain its own box could have paid for.

    The order is the one `_consume_due_tick` records as mechanical: the credential is
    resolved first, and its raise for a lane that cannot run at all (`NeedsAuth`,
    `ProviderNotConfigured`) is kept and deliberately not swallowed here — a lane that
    cannot run is not a lane that was declined for cost, and the two must not read alike.

    The line is AC (d)'s accounting record: both inputs and the decision, so a reader of
    the log can tell a declined chain from a stalled one without the row. A decline also
    carries the `guard=` token every other silent exit of this module prints, so the one
    guard that was never silent still reads alike; `not_pro` is the token for "the pass
    spends platform tokens and its owner has no unlimited plan", which is exactly the
    decline this predicate makes. The prose is phrased to collide with neither existing
    assertion on log prose (no `not moved`, and it does not begin `curator pass=`).
    """
    from ..services import agent_service, billing_service, scoped_curation_service

    metered = await scoped_curation_service.require_run_auth(agent, workspace=workspace)
    pro = await billing_service.is_pro(UUID(str(agent["user_id"])))
    allowed = not metered or pro
    logger.info(
        "agent schedule: curator %s may chain its next pass: metered=%s is_pro=%s -> %s",
        agent["id"],
        metered,
        pro,
        (
            "chaining"
            if allowed
            else "declining, this pass would spend what the allowance rations guard=not_pro"
        ),
    )
    if not allowed:
        # The row carries the same token the line above just printed: a cost decline
        # recorded inside the one predicate that answers it covers both callers (the
        # catch-up chain's cost hop and `_run_curator_locked`'s catchup block) with one
        # codepath, so the token is never spelled at a call site.
        await agent_service.record_chain_stop(UUID(str(agent["id"])), "not_pro")
    return allowed


async def _dispatch_curator_catchup(
    agent: dict,
    run_started: datetime,
    *,
    workspace=_WORKSPACE_UNSET,
    after_ceiling: bool = False,
    drained: bool = False,
) -> None:
    """A dispatch failure must not undo the work the run left behind.

    `after_ceiling` says the run ended on its own ceiling rather than on a broken
    curator, which is the one case where the outcome row says `failed` and the chain
    still has to continue: the passes under that failure completed and checkpointed.

    `drained` says the run was working a history drain, so the progress the chain must
    see is the drain pair's, not the watermark's.
    """
    from ..services import alert_service

    try:
        await _queue_curator_catchup(
            agent,
            run_started,
            workspace=workspace,
            after_ceiling=after_ceiling,
            drained=drained,
        )
    except Exception:
        logger.exception("agent schedule: catch-up dispatch failed for agent %s", agent["id"])
        # Asked before the call, never caught after it: a mode that sends no
        # operational alerts makes send_alert raise, and a raise here would
        # replace the failure this alert exists to report.
        if alert_service.alerts_enabled():
            await alert_service.send_alert(
                f"Curator catch-up dispatch failed for agent {agent['id']}; "
                "the completed batch and its checkpoint are preserved."
            )


async def _queue_curator_catchup(
    agent: dict,
    run_started: datetime,
    *,
    workspace=_WORKSPACE_UNSET,
    after_ceiling: bool = False,
    drained: bool = False,
) -> None:
    """Queue the next pass of a catch-up chain, or say in the log why the chain stops.

    There is NO cap on the number of passes. A cap below an account's daily input leaves it
    permanently behind: the busiest developer accounts add 2-5 million characters each weekday,
    one pass reads at most 200,000 (`scoped_curation_service._MAX_INPUT_CHARS`), and a bound of
    8 passes a day left such a wiki 18 days stale. A bound derived from the monthly curator
    allowance cannot be raised into usefulness either — at shipped defaults it floors at 147
    chained passes of a walled run, which is below what that same account needs in one day, so
    the mechanism it supposedly bounded never ran and the lane stayed behind while every gate
    reported health.

    The chain ends by itself instead: it continues only after a pass that succeeded AND moved a
    position forward AND left input waiting, and each hop re-answers `_chain_permitted`, which is
    the entitlement. What that leaves unbounded is the count of passes, and the only thing a pass
    can spend on an unmetered chain is inference on the deployment's own endpoint — which is what
    `CURATOR_DRAIN_MAX_CONCURRENT_TURNS` bounds for parts and `_MAX_CONCURRENT_SCOPES` bounds
    inside one pass. `_alert_stale_curators` reports a lane that still falls behind.
    """
    from ..services import agent_service, curation_service, scoped_curation_service

    if workspace is _WORKSPACE_UNSET:
        workspace = await scoped_curation_service.workspace_for_agent(agent)
    current = await agent_service.get_agent_by_id(UUID(str(agent["id"])))
    if drained:
        # A draining run progressed on its drain pair, and the watermark says nothing
        # about it: the backlog being drained sits BEHIND that watermark by design, so a
        # gate watching the watermark would read a lane that just committed a pass as one
        # that got nowhere and stop the chain on the pass that needed the next one most.
        #
        # What counts as that progress is the derived column moving or a slot's COMMITTED
        # edge moving, and deliberately not the jsonb comparing unequal: `claim_drain_part`
        # writes `claim_expires_at` into a slot of this same jsonb, so a whole-cursor compare
        # cannot tell a claim from a commit and would re-arm the chain for a dispatch that
        # committed nothing. `drain_newest_edge` reads slots' `through` only, and a serial
        # pair has no slots at all — it answers None on both sides there, so the column alone
        # decides and today's un-parted `_commit_personal_drain` behaviour is unchanged.
        progressed = (
            current["drain_through"] != agent["drain_through"]
            or curation_service.drain_newest_edge(current.get("drain_cursor") or {})
            != curation_service.drain_newest_edge(agent.get("drain_cursor") or {})
        ) and curation_service.drain_of(current) is not None
    else:
        through = current["curated_through"]
        before = agent["curated_through"]
        # An EMPTY cursor says the last batch read everything up to its own watermark, so the
        # position moved as far as this window reaches and a follow-on pass would run on nothing:
        # input that arrived during the run waits for the next scheduled tick. A cursor with
        # unread slots left is the batch that stopped at its budget, which is the pass owed another.
        progressed = not (
            through is None
            or (
                before is not None
                and through <= before
                and current.get("curation_cursor") == agent.get("curation_cursor")
            )
        ) and bool(current.get("curation_cursor"))
    # Sequential rather than one compound `or`, in the same order, so the condition that
    # ended the chain is the condition the log names. A chain stopped by a lapsed Pro
    # entitlement and a chain that finished must not read as the same line.
    if current["run_mode"] != "scheduled":
        logger.info(
            "agent schedule: curator %s catch-up chain stopped guard=curator_off run_mode=%s",
            agent["id"],
            current["run_mode"],
        )
        await agent_service.record_chain_stop(UUID(str(agent["id"])), "curator_off")
        return
    # A failure ends the chain, except the failure a ceiling causes: that one has
    # completed passes behind it and unread material in front of it.
    if current["last_run_outcome"] != "ran" and not after_ceiling:
        logger.info(
            "agent schedule: curator %s catch-up chain stopped guard=outcome_not_ran outcome=%s",
            agent["id"],
            current["last_run_outcome"],
        )
        await agent_service.record_chain_stop(UUID(str(agent["id"])), "outcome_not_ran")
        return
    # A missing checkpoint is the run that committed no pass, so it is the same stop as a
    # checkpoint that did not move: either way there is no progress to chain onto.
    if not progressed:
        logger.info(
            "agent schedule: curator %s catch-up chain stopped guard=no_progress", agent["id"]
        )
        await agent_service.record_chain_stop(UUID(str(agent["id"])), "no_progress")
        return
    # What the next pass costs is `_chain_permitted`'s question, and it writes its own
    # line carrying both answers and the decision it made from them.
    if not await _chain_permitted(current, workspace):
        return
    if not await _pending_input(current, workspace):
        logger.info(
            "agent schedule: curator %s catch-up chain stopped guard=no_pending_input",
            agent["id"],
        )
        await agent_service.record_chain_stop(UUID(str(agent["id"])), "no_pending_input")
        return
    # Advancing is what a chain always required, and the ceiling case keeps that: the
    # progress gate above refuses a cut run that checkpointed no pass, so a lane that
    # cannot get through even one pass is never turned into a chain of paid retries.
    # Permission revocation still ends it, and no personal run is paid here.
    # A lane that stays closed on a free account is closed by that predicate, not by a
    # test of which lane it is: `_chain_permitted` asks what the next pass costs, and a
    # personal run dialing the customer's own endpoint answers "nothing the allowance
    # rations", which is why a founder-account drain of months of history chains at all.
    # `metered=False` here because the PLATFORM is the trigger for a follow-on
    # pass, not because of which endpoint it dials; `platform_initiated` below is
    # that trigger, said in the open. Metering this chain is deferred to the
    # first paid tier by operator directive (STAS-423).
    run_curator_now.apply_async(
        args=[str(agent["id"])],
        kwargs={"metered": False, "platform_initiated": True, "catchup": True},
        countdown=15,
    )


# During a scope's first day its wiki updates after every conversation, not
# just on the nightly tick — a user who just signed up (or a developer who
# just activated the platform) watches the wiki grow while they get set up.
# Debounced so a stream of event batches coalesces into at most one run per
# window; the agent's Redis turn lock already prevents overlapping runs.
FIRST_DAY_HOURS = 24
FIRST_DAY_DEBOUNCE = timedelta(minutes=10)


@celery.task(name="backend.tasks.agent_schedules.first_day_curator_tick")
def first_day_curator_tick(scope_user_id: str) -> None:
    run_async(_first_day_curator_tick(UUID(scope_user_id)))


def _within_first_day(created_at: datetime, now: datetime) -> bool:
    return created_at >= now - timedelta(hours=FIRST_DAY_HOURS)


async def _first_day_curator_tick(scope_user_id: UUID) -> None:
    from ..services import agent_service, end_user_service, user_service

    now = datetime.now(UTC)

    # Personal (and workspace-internal) Memory wiki, anchored to signup time.
    scope_user = await user_service.get_user_by_id(scope_user_id)
    if scope_user is not None and _within_first_day(scope_user["created_at"], now):
        agent = await agent_service.get_or_create_curator(scope_user_id)
        await _maybe_dispatch_first_day_run(scope_user_id, agent, now)

    # External cross-user wiki, anchored to developer-platform activation.
    workspace = await end_user_service.workspace_for_scope(scope_user_id)
    if (
        workspace is not None
        and workspace["external_wiki_folder_id"] is not None
        and _within_first_day(workspace["created_at"], now)
    ):
        agent = await agent_service.get_or_create_curator(scope_user_id, wiki="external")
        await _maybe_dispatch_first_day_run(scope_user_id, agent, now)


async def _maybe_dispatch_first_day_run(scope_user_id: UUID, agent: dict, now: datetime) -> None:
    """Dispatch a new account's first curator run, or say why it was not dispatched.

    Every early return reports itself. This task ran once per account and returned
    `succeeded` in milliseconds whether it dispatched a curator or no-opped, so an
    account whose lane never resolved looked healthy: measured on the live deployment,
    six Memory curators sat stale for months with pending changes (the oldest from
    2026-09-01) while this tick kept reporting success. The reason is one NAME per
    state, because the row's outcome tokens are not this function's to widen.
    """
    from ..services import agent_auth, scoped_curation_service

    if agent["run_mode"] != "scheduled":
        logger.info(
            "first-day curator tick: agent %s not dispatched (run_mode_off)",
            agent["id"],
        )
        return
    # A curator that has never run skips the debounce: its seeded last_run_at
    # is the backfill point (~account creation), which would otherwise mute
    # the very first conversations after signup.
    if (
        agent["last_run_outcome"] is not None
        and agent["last_run_at"]
        and agent["last_run_at"] > now - FIRST_DAY_DEBOUNCE
    ):
        logger.info(
            "first-day curator tick: agent %s not dispatched (debounced_until=%s)",
            agent["id"],
            agent["last_run_at"] + FIRST_DAY_DEBOUNCE,
        )
        return
    workspace = await scoped_curation_service.workspace_for_agent(agent)
    try:
        await scoped_curation_service.require_run_auth(agent, workspace=workspace)
    except (agent_auth.NeedsAuth, agent_auth.ProviderNotConfigured) as e:
        # WARNING, not INFO: a lane that never resolves is the state that leaves a
        # curator stale with pending changes while this tick reports success, and the
        # words come from the site that knows which of those states this is.
        logger.warning(
            "first-day curator tick: agent %s not dispatched (no_lane): %s",
            agent["id"],
            e,
        )
        return
    if not await _pending_input(agent, workspace):
        logger.info(
            "first-day curator tick: agent %s not dispatched (no_pending_input)",
            agent["id"],
        )
        return
    # Unmetered, and platform-triggered, for the same reason: the platform is the
    # trigger, so the run must not eat the scope's free monthly curator allowance,
    # and only a curator the user left switched on may be run at all. The `await`
    # above is taken for its side effect (refuse an unrunnable lane); the metering
    # answer is not consulted because this trigger is unmetered either way.
    run_curator_now.delay(str(agent["id"]), metered=False, platform_initiated=True)


async def _run_due() -> int:
    from ..services import (
        agent_service,
        scoped_curation_service,
        sprite_agent_service,
    )

    now = datetime.now(UTC)
    stamp = now.strftime("%Y%m%d%H%M")
    dispatched = 0
    for agent in await agent_service.list_scheduled():
        if not _is_due(agent["schedule_cron"], agent["last_run_at"], now):
            continue
        workspace = await scoped_curation_service.workspace_for_agent(agent)
        # `None` on every path that queues nothing, so the answer below cannot be confused
        # with the lane's own metering answer: `False` is a real dispatch (an unmetered
        # local box), and it is the only thing besides `True` that may reach the queue.
        metered: bool | None = None
        try:
            async with _run_lock(agent, workspace):
                agent = await agent_service.get_agent_by_id(UUID(str(agent["id"])))
                if _is_due(agent["schedule_cron"], agent["last_run_at"], now):
                    metered = await _consume_due_tick(agent, workspace)
        except sprite_agent_service.TurnInProgress:
            # The curator's own run holds the fence, and no gate of this tick ran, so no
            # clock slot was consumed and no meter row written: this agent simply keeps its
            # next tick. Nothing is queued here either — a task that found the same fence
            # held would only be the skip this path exists to avoid.
            continue
        # Queued OUTSIDE the fence, which is what the split above exists for: the worker
        # takes the same lock, so a task queued while the beat still holds it starts, finds
        # the fence held, and skips a run whose tick this beat already paid for.
        if metered is not None:
            run_scheduled_agent.delay(str(agent["id"]), stamp, metered=metered)
            dispatched += 1
    return dispatched


async def _consume_due_tick(agent, workspace) -> bool | None:
    """Apply the gates to a tick that is due, and answer what the queue needs.

    None means a gate stopped this tick: the caller queues nothing and the tick has already
    resolved itself through `mark_run_skipped`, which consumed the clock slot and filed the
    meter row. True/False is the metering answer for the run the caller must now queue, and it
    travels rather than being re-guessed at the dispatch site, because the credential that
    decides it is resolved once here, before any gate.

    Nothing here queues. The caller does it after releasing the run fence, which is the only
    ordering in which the worker can take that fence at all.
    """
    from ..config import settings
    from ..services import (
        agent_auth,
        agent_run_accounts,
        agent_service,
        billing_service,
        scoped_curation_service,
    )

    user_id = UUID(str(agent["user_id"]))
    # One clock for the whole gate sequence, so a tick that stops at a gate reports
    # the seconds the decision cost. Those ticks buy no model turn, and a week of
    # them on a lane that has been refusing all night is a real cost an operator
    # asking about the week is entitled to see.
    gate_started = time.monotonic()
    lane = agent_run_accounts.lane_of(workspace=workspace, is_curator=agent["is_curator"])
    # Resolve the credential first, before any gate and before any counter. That
    # order is mechanical, not stylistic: the allowance gate may only be applied
    # to a lane the platform pays tokens for, so the metering answer has to exist
    # before the gate can be evaluated at all. It also changes which reason a
    # tick reports when BOTH states are true (a spent allowance and no runnable
    # credential): the row now says `skipped_no_credential` where it said
    # `skipped_credits`, because the credential is the actionable one. Neither
    # state moves the counter. Pinned by AC10.
    try:
        metered = await scoped_curation_service.require_run_auth(agent, workspace=workspace)
    except (agent_auth.NeedsAuth, agent_auth.ProviderNotConfigured) as e:
        # WARNING, not INFO: this skip recurs every tick forever, INFO drowns
        # in a beat that ticks every minute, and `docker compose logs` is the
        # first place a self-hoster looks. The row shows the same block.
        #
        # The cause is the caught exception's own words, spoken by the site that knows
        # it (`agent_auth.resolve`, `_managed`, `require_answered_endpoint`,
        # `require_route`, `require_cross_account_lane`): which state this is -- no
        # credential connected, the account's flagged box not answering, a pinned cloud
        # provider that is not connected, a cross-account lane the account default
        # refuses -- is not something this site can tell from the exception's TYPE, and
        # naming `ANTHROPIC_API_KEY` here blamed the backend's key for lanes that never
        # read it (ruling 11).
        logger.warning("agent schedule: no runnable model for agent %s: %s", agent["id"], e)
        await agent_service.mark_run_skipped(
            agent["id"],
            "no_credential",
            cost=agent_run_accounts.RunAccount(
                lane=lane, wall_seconds=time.monotonic() - gate_started
            ),
        )
        return None
    # Sleep-time compute is metered: free accounts get a monthly curator
    # allowance; Pro and enterprise are unlimited. A lane on the customer's own
    # endpoint costs the platform no tokens, so it has no allowance to spend and
    # this gate does not apply to it.
    if (
        agent["is_curator"]
        and metered
        and agent_service.free_allowance_spent(agent)
        and not await billing_service.is_pro(user_id)
    ):
        # WARNING, for the same reason as the no-credential skip below: this fires
        # once per tick in a beat that ticks every minute, and INFO there is
        # unreadable on the self-hosted box where `docker compose logs` is the only
        # console. The difference from that skip is that this one is a spend limit
        # the operator can lift, and the lane behind it is a backlog that will never
        # drain while it stands — so both numbers are named, not just the fact.
        # The count printed is the one that WORKED, not a value this tick moved.
        logger.warning(
            "agent schedule: curator monthly allowance spent for user %s (%s of %s runs used "
            "this month) — every tick will skip until the allowance is raised or the account "
            "goes Pro",
            user_id,
            agent_service.month_runs_used(agent),
            settings.FREE_CURATOR_RUNS_PER_MONTH,
        )
        await agent_service.mark_run_skipped(
            agent["id"],
            "credits",
            cost=agent_run_accounts.RunAccount(
                lane=lane, wall_seconds=time.monotonic() - gate_started
            ),
        )
        return None
    # Cost gate: skip the curator (and the sprite wake) when nothing changed
    # since its watermark. Idle users cost one EXISTS per day.
    if agent["is_curator"] and not await _pending_input(agent, workspace):
        await agent_service.mark_run_skipped(
            agent["id"],
            "no_changes",
            cost=agent_run_accounts.RunAccount(
                lane=lane, wall_seconds=time.monotonic() - gate_started
            ),
        )
        return None
    # The only path that charges: this tick dispatched a real run, so it consumes
    # the clock slot and, on a metered lane, one run of the allowance. Every skip
    # above resolved its tick through `mark_run_skipped` and touched no counter.
    # This applies to every due agent, curator or not — the counter means worked
    # runs for all of them; only the allowance GATE stays curator-only.
    await agent_service.mark_run(agent["id"], metered=metered)
    return metered


async def _run_scheduled_agent(agent_id: UUID, stamp: str, metered: bool = True) -> None:
    from ..services import (
        agent_run_accounts,
        agent_service,
        scoped_curation_service,
        sprite_agent_service,
    )

    # Named before the agent is even loaded, so the personal-lane deferral below can
    # price a dispatch that never reached the turn.
    dispatch_started = time.monotonic()
    try:
        agent = await agent_service.get_agent_by_id(agent_id)
    except ValueError:
        # Deleted between the beat tick and this run — nothing to do, and no
        # agent row left to record a failure on.
        logger.info("agent schedule: agent %s deleted before its run", agent_id)
        return
    workspace = await scoped_curation_service.workspace_for_agent(agent)
    try:
        async with _run_lock(agent, workspace):
            agent = await agent_service.get_agent_by_id(agent_id)
            await _run_scheduled_locked(agent, stamp, workspace, metered)
    except sprite_agent_service.TurnInProgress:
        if workspace is not None:
            # Upstream's scoped lane: this dispatch charged and ran nothing, so its
            # own credit comes back (`test_busy_scoped_curator_refunds_only_skipped_run`).
            # A scoped lane is metered by definition (the backend's key pays), but the
            # value travels rather than being re-guessed here.
            await _skip_busy_curator(
                agent_id,
                metered=metered,
                cost=agent_run_accounts.RunAccount(
                    lane=agent_run_accounts.lane_of(
                        workspace=workspace, is_curator=bool(agent["is_curator"])
                    ),
                    reason="already_running",
                    wall_seconds=time.monotonic() - dispatch_started,
                ),
            )
            return
        # The personal lane's fence is ours, and the rule that comes with it: a
        # dispatch that never held the fence owns nothing to write, and the monthly
        # credit is one of those writes. The beat charged this tick when it dispatched,
        # and the run holding the fence is the one that spends it, so a refund here
        # takes back the price of a curation that is happening right now. A broker
        # requeue makes such a copy routine: measured on the founder stack 2026-10-01,
        # a 3600-second visibility timeout re-delivered a dispatch whose original was
        # 60 minutes into a 90-minute run.
        logger.info(
            "agent %s has a run in flight — this dispatch defers to it and writes no agent state",
            agent_id,
        )
        # The meter still gets its row: the dispatch is over, and its seconds and its
        # reason are what an operator asking what the week cost is asking about. What it
        # does NOT write is the `agents` row — that belongs to the run in flight, which
        # will resolve it itself. Append-only meter, untouched shared state.
        await agent_run_accounts.record(
            agent_id,
            "skipped",
            agent_run_accounts.RunAccount(
                lane=agent_run_accounts.lane_of(
                    workspace=workspace, is_curator=bool(agent["is_curator"])
                ),
                reason="already_running",
                wall_seconds=time.monotonic() - dispatch_started,
            ),
        )


async def _run_scheduled_locked(agent, stamp, workspace, metered: bool = True):
    from ..database import get_pool
    from ..services import (
        agent_run_accounts,
        agent_service,
        alert_service,
        curation_service,
        sprite_agent_service,
    )

    agent_id = UUID(str(agent["id"]))
    if agent["run_mode"] != "scheduled":
        # The beat charged and stamped this tick before it dispatched it, and a clean
        # return out of here is exactly what `_run_guarded` reads as success: the row would
        # keep `started`, its credit would stay spent, `last_run_error` would stay NULL and
        # nothing would log — the only post-charge exit on this file with no owner for its
        # row. So the tick resolves itself, on the same compare-and-set the escape guard
        # uses (it cannot stamp a row another arm already resolved, and it refunds inside
        # the same write, which is why the metered answer travels rather than being
        # re-guessed). Deliberately NOT the body's `except Exception`: that one alerts, and
        # an agent switched to manual mid-dispatch is not an outage.
        cause = f"agent run resolved without running: run_mode={agent['run_mode']}"
        flipped = await agent_service.resolve_started_runs([agent_id], cause, metered=metered)
        if flipped:
            logger.error(
                "agent schedule: agent %s was dispatched after its run mode changed: %s",
                agent_id,
                cause,
            )
        return
    user_id = UUID(str(agent["user_id"]))
    now = datetime.now(UTC)
    # The position this dispatch loaded IS the position its run reads from, so it is
    # captured before the run starts: the lanes that commit outside the run fence
    # their completion write on it, so the position written against and the position
    # read cannot drift; a move under the run fails loudly.
    read = curation_service.position_of(agent)
    # A history drain left open by an earlier dispatch owns the next run's read too, and
    # the beat's tick is such a next run: it must commit on the drain pair rather than
    # `mark_curated`, whose monotone clamp would refuse a boundary read from behind the
    # watermark and log the drain's progress as a discarded run.
    drain = curation_service.drain_of(agent)
    # The beat's tick is a scheduled personal dispatch too, so the same door decides here what
    # it decided in `_run_curator_locked` — one question, two call sites: does this lane need
    # the coordinator rather than a turn of mine? Both halves hand over. A tick that would
    # seed a drain seeds it and hands over. A tick that meets an ALREADY-planned row hands
    # over too: this body has no write phase worth spending on a planned row — `advance_drain`
    # refuses an un-parted pass on one outright — so the coordinator branch inside
    # `_run_curator_locked` owns it (fold what is ready, cut and dispatch free parts, resolve
    # the row), and the serial path below only ever sees legacy unplanned pairs. The fence
    # stays the loud backstop for any future un-parted writer; this door just keeps a
    # scheduled tick from walking into it. `metered=False` because the beat already charged
    # this tick in `_consume_due_tick` — the one `mark_run` this path may make per tick is the
    # one that dispatched it — and `platform_initiated=True` because the beat is the trigger.
    if (
        agent["is_curator"]
        and workspace is None
        and (drain is None or curation_service.drain_is_planned(agent))
    ):
        if drain is not None:
            # Already planned: hand the row straight to the coordinator branch. The seeding
            # guard there is a no-op on a planned row (`_plan_backlog_drain` would only
            # re-seed it), so the hand-off lands on the coordinator with no interference.
            await _run_curator_locked(
                agent,
                workspace,
                full_history=False,
                metered=False,
                catchup=False,
                platform_initiated=True,
            )
            return
        seeded = await _plan_backlog_drain(agent, now=now)
        if seeded is not None:
            await _run_curator_locked(
                seeded,
                workspace,
                full_history=False,
                metered=False,
                catchup=False,
                platform_initiated=True,
            )
            return
    if drain is not None:
        agent = {
            **agent,
            "curated_through": drain[0],
            "curated_through_event_id": None,
            "curation_cursor": drain[1],
        }
    # The beat's own tick into a personal wiki lane is the run that actually cures
    # founder lanes, so it pays for the same priced part `_run_curator_locked` hands:
    # without it this path keeps reading the whole unread delta, hits its wall before
    # its first checkpoint, and reports `failed` nightly while the watermark holds.
    personal_turn = agent["is_curator"] and workspace is None and drain is None
    window = await curation_service.personal_window(agent, now) if personal_turn else None
    # Named before the `try`: the failure branch below prices the run too, and a raise
    # could leave a name it reaches for unbound.
    turn_started = time.monotonic()
    lane = agent_run_accounts.lane_of(workspace=workspace, is_curator=agent["is_curator"])
    # Same three facts the curator body reports, earned the same way: what the pass was
    # priced with, what it was actually shown, and whether it committed. The sprite and
    # scoped branches never earn them and leave them NULL rather than inventing them.
    handed = window.budget if window is not None else None
    characters_read: int | None = None
    committed: bool | None = None
    try:
        await _run_turn(agent, stamp, workspace, read, drain is not None, window)
        if agent["is_curator"] and workspace is None:
            # `now` predates the run, so changes made during it stay ahead of
            # the watermark and are picked up next time. If the delta
            # overflowed the event cap, the watermark stops at the last event
            # that fit — the overflow drains on subsequent runs. Bookkeeping
            # failures share the run's try so they also record last_run_error
            # and alert, instead of dying as a bare task error. The completion
            # write is a compare-and-set on the position this run read, so an
            # ingest rewind or an overlapping run cannot be written over.
            if drain is not None:
                pass_budget = await curation_service.drain_budget_of(agent)
            elif window is not None:
                pass_budget = window.budget
            else:
                pass_budget = None
            handed = pass_budget
            through = await curation_service.complete_through(
                user_id,
                curation_service.position_of(agent),
                window.until if window is not None else now,
                agent["curator_wiki"],
                agent.get("curator_folder_id"),
                # The beat's tick into a drain in flight is a drain pass: it is cut by the
                # same budget, or its boundary would stand further ahead than the feed it
                # was handed and the drain would claim characters nobody showed the model.
                # The personal tick commits through the edge its turn was shown, against
                # the budget that edge was cut by.
                max_event_chars=pass_budget,
            )
            if drain is not None:
                await _commit_personal_drain(agent, read, drain, through)
            elif personal_turn:
                await agent_service.mark_curated(agent_id, read, through)
                if window is not None:
                    # The one measurement of this run's reading phase, handed to the meter
                    # and to the row alike — the beat's sibling of the manual dispatch's
                    # pair, so neither body holds a number the other does not print.
                    read_seconds = await sprite_agent_service.read_phase_seconds(agent, stamp)
                    _log_personal_pass(agent_id, through, window, read_seconds)
                    # The batch's own size, never the budget it was priced at: the same
                    # distinction `_log_personal_pass` prints on the line above.
                    characters_read = window.characters
            committed = True
        await agent_service.mark_run_succeeded(
            agent_id,
            cost=agent_run_accounts.RunAccount(
                lane=lane,
                wall_seconds=time.monotonic() - turn_started,
                characters_handed=handed,
                characters_read=characters_read,
                committed=committed,
            ),
        )
        # Filed after the watermark and the outcome row are durable, never before: a
        # sample write that failed must not strand a pass whose pages are already written.
        if window is not None:
            await _sample_personal_pass(agent, window, read_seconds)
    except Exception as e:
        if workspace is not None and isinstance(e, sprite_agent_service.TurnInProgress):
            await _skip_busy_curator(
                agent_id,
                metered=metered,
                cost=agent_run_accounts.RunAccount(
                    lane=lane,
                    reason="already_running",
                    wall_seconds=time.monotonic() - turn_started,
                    characters_handed=handed,
                ),
            )
            return
        logger.exception("agent schedule: run failed for agent %s", agent_id)
        await agent_service.mark_run_failed(
            agent_id,
            str(e),
            metered=metered,
            cost=_failed_cost(lane, e, time.monotonic() - turn_started, handed),
        )
        if (
            window is not None
            and isinstance(e, sprite_agent_service.RunCeilingExceeded)
            and not e.by_user
        ):
            # Named rather than caught by the bare `except` above: a run that died of a
            # broken query knows nothing about the cost of a character, and filing its
            # seconds as a price would move later grants for a reason that has nothing to
            # do with what a character costs. A run the wall cut knows exactly one thing
            # worth filing — the grant it was handed, over the seconds its own reading spent.
            # A turn the operator stopped is not that run: it reports `failed` and alerts
            # exactly as it did, and its seconds went into a feed it abandoned, so it
            # teaches nothing.
            await _file_personal_cut(agent, window, stamp)
        email = await get_pool().fetchval("SELECT email FROM users WHERE id = $1", user_id)
        # Asked before the call, never caught after it: a mode that sends no
        # operational alerts makes send_alert raise, and a raise here would
        # replace the failure this alert exists to report.
        if alert_service.alerts_enabled():
            await alert_service.send_alert(
                f"Scheduled agent run failed: {agent['name']!r} for {email}: {str(e)[:300]}"
            )
    else:
        await _dispatch_curator_catchup(
            agent,
            now,
            workspace=workspace,
            drained=drain is not None,
        )


@celery.task(name="backend.tasks.agent_schedules.reap_stranded_runs")
def reap_stranded_runs() -> int:
    return run_async(_reap_stranded_runs())


async def _reap_stranded_runs() -> int:
    """Resolve lanes whose run died without resolving them, and free their locks.

    The in-process escape guard cannot catch every death: a child killed by the
    hard time limit, the memory-recycle, or a SIGKILL never returns from
    `run_async`, so nothing runs in it. This is the backstop for those, and it is
    a beat sweep precisely because it must fire with nobody alive to call it.

    The write is the same compare-and-set the guard uses — one statement for the
    whole sweep rather than a write per lane, and a lane that resolved itself
    between the read and the write is not touched. Locks are keyed by agent id,
    so freeing them needs no second query either.

    The allowance is deliberately not refunded: `mark_run` stores no metering
    flag, so a sweep cannot tell a credit the run was charged for from one the
    platform ran unmetered, and guessing would move a user's monthly allowance
    either way. The sweep repairs the lane, not the accounting, and its alert says
    so.

    Selection does not condition on the lane being runnable. A curator its owner
    paused between the beat's dispatch and the run's own gate is one of the lanes
    this exists to free, and waiting for it to look runnable again waits forever.
    Nor does it touch source sync lanes: those have their own termination path
    (`tasks/sources.py`, test_sync_lane_termination.py), and a second owner would
    only race it.
    """
    from ..database import get_pool
    from ..services import agent_service, alert_service, sprite_agent_service

    stale = await get_pool().fetch(
        "SELECT id FROM agents"
        " WHERE last_run_outcome = 'started'"
        "   AND last_run_at < now() - make_interval(secs => $1)",
        REAP_STRIKE_AGE_SECONDS,
    )
    if not stale:
        return 0

    cause = (
        "agent run never resolved its lane: no worker was left alive behind it, "
        "so the stranded-run sweep recorded it as failed"
    )
    flipped = await agent_service.resolve_started_runs(
        [row["id"] for row in stale], cause, metered=False
    )
    for lane in flipped:
        await sprite_agent_service.drop_agent_run_lock(lane["id"])
    # The resolution and the lock drop above are already durable, so a mode that
    # sends no operational alerts may not cost a lane its repair. The sweep's own
    # summary line below is the record in that mode.
    if alert_service.alerts_enabled():
        for lane in flipped:
            await alert_service.send_alert(
                f"Stranded agent run resolved: lane {lane['id']} ({lane['name']}) held "
                f"'started' past the {REAP_STRIKE_AGE_SECONDS}s run-lock TTL. Recorded as "
                f"failed and its run lock released; allowance untouched. Cause: {cause}"
            )
    logger.error("stranded-run sweep resolved %d lane(s): %s", len(flipped), cause)
    return len(flipped)


# Pending input older than this is stale even when individual batches succeed.
# One bad night must not page.
STALE_CURATOR_HOURS = 48


@celery.task(name="backend.tasks.agent_schedules.alert_stale_curators")
def alert_stale_curators() -> int:
    return run_async(_alert_stale_curators())


async def _alert_stale_curators() -> int:
    """Alert on curators whose watermark stopped advancing despite pending
    changes. Alerting on the stale *outcome* catches every cause — dead
    provider keys, harness bugs, a wedged beat — where per-run failure alerts
    only catch runs that started. Successful runs with an undrained backlog
    also qualify. A designed skip stays quiet *as a skip*: the row resolves
    explicitly and names its reason, and no page is raised for it. The one
    exception is the monthly-allowance stop, which is a skip the row resolves
    correctly and the drain cannot survive: a lane frozen there looks healthy
    forever, so the stale watermark now reports it as allowance exhaustion.

    Which edge is measured: `GREATEST(curated_through, drain_through)` — the further of the
    lane's two positions. A descending drain commits its windows and moves its own column while
    the incremental watermark has not moved yet, and a lane doing exactly that is the definition
    of NOT stale, so asking the watermark alone would page every curator that ever started a
    descent. The seed keeps this honest rather than merely quieter: a just-seeded descent's
    column names the watermark it started BEHIND, never the seam it hopes to reach, so the alert
    judges the lane on ground it really has, and only a committed boundary ever moves that
    column. NULL semantics are SQL's and are not papered over here: `GREATEST` ignores NULL
    arguments, so a curator that has never run (both NULL) yields NULL, fails the comparison, and
    is not selected, while a lane with a watermark and no drain in flight behaves as it did.

    That same `GREATEST` is SELECTed as `live_edge` and is the instant the rest of this function
    reasons about — the cron grace and the report line both read it — because the number that
    paged is the number a reader should see, and a line built from `curated_through` alone would
    format a NULL for the one lane the predicate legitimately selected: the external curator's
    watermark is zeroed by `end_user_service`'s archive-and-reset without touching its drain
    pair, and a descent seeded on such a lane deliberately never writes that watermark. A
    `None` in an f-string with a datetime spec raises inside this watchdog and reports no curator
    at all, which is a watchdog deleted by its own formatting.
    """
    from ..database import get_pool
    from ..services import alert_service

    now = datetime.now(UTC)
    cutoff = now - timedelta(hours=STALE_CURATOR_HOURS)
    rows = await get_pool().fetch(
        """
        SELECT a.*, GREATEST(a.curated_through, a.drain_through) AS live_edge, u.email
        FROM agents a JOIN users u ON u.id = a.user_id
        WHERE a.is_curator AND a.run_mode = 'scheduled'
          AND GREATEST(a.curated_through, a.drain_through) < $1
          AND a.last_run_outcome IN ('started', 'failed', 'ran', 'skipped_credits')
        """,
        cutoff,
    )
    from ..services import scoped_curation_service

    stale = []
    for row in rows:
        # A slow cron gets one full interval plus a day's grace, measured against the live
        # edge. Ours asked the cron when the NEXT firing after that edge fell and granted a
        # day from it, which pages a weekly curator on the second day of a week it was never
        # scheduled to run in; upstream's interval is the same allowance read the right way.
        # A daily curator with an old undrained backlog still alerts after 48 hours, even
        # though every nightly run succeeds.
        if row["last_run_outcome"] == "ran":
            try:
                firings = croniter(row["schedule_cron"], now)
                first = firings.get_next(datetime)
                interval = firings.get_next(datetime) - first
                grace = max(timedelta(hours=STALE_CURATOR_HOURS), interval + timedelta(hours=24))
                if row["live_edge"] >= now - grace:
                    continue
            except (ValueError, KeyError, TypeError):
                pass
        workspace = await scoped_curation_service.workspace_for_agent(dict(row))
        if await _pending_input(dict(row), workspace):
            stale.append(row)
    if not stale:
        return 0
    lines = []
    for row in stale:
        if row["last_run_outcome"] == "skipped_credits":
            # Named by its allowance, not by `last_run_error`: `mark_run_skipped`
            # writes the outcome and nothing else, so the error column still holds
            # whatever an unrelated earlier run left in it. The CEO decision this
            # line exists to trigger needs the size of what is frozen beside the
            # number of runs spent, read for this lane's own wiki and folder and at the
            # position the lane is actually live on — a drain that has been committing
            # for a month has a different remainder than the watermark advertises.
            from ..config import settings
            from ..services import agent_service, curation_service

            backlog = await curation_service.curator_readout(
                UUID(str(row["user_id"])),
                dict(row),
                folder_id=row["curator_folder_id"],
            )
            detail = (
                f"curator credits spent: monthly allowance exhausted, "
                f"{agent_service.month_runs_used(dict(row))} of "
                f"{settings.FREE_CURATOR_RUNS_PER_MONTH} runs used; "
                f"{backlog['distinct_events']} distinct events pending "
                f"({backlog['raw_rows']} raw rows) counted from {backlog['read_from']}"
                f"{', a history drain rather than the watermark' if backlog['draining'] else ''}"
                f" — dispatch cannot resume until the "
                f"allowance is raised or the account goes Pro"
            )
        else:
            outcome = {
                "ran": "backlog remains after a successful batch",
                "failed": "last run failed without an error message",
                "started": "run started but never resolved",
            }[row["last_run_outcome"]]
            detail = (row["last_run_error"] or outcome)[:200]
        lines.append(
            f"- {row['email']}: live edge (watermark or drain, whichever is further) "
            f"{row['live_edge']:%Y-%m-%d %H:%M} UTC ({detail})"
        )
    # Asked before the call, never caught after it: a mode that sends no
    # operational alerts makes send_alert raise, and a raise here would
    # replace the failure this alert exists to report.
    report = (
        f"{len(stale)} Memory curator(s) stale >{STALE_CURATOR_HOURS}h with pending changes:\n"
        + "\n".join(lines)
    )
    # The record comes first and in every mode: a watchdog that only speaks by
    # delivering goes silent on exactly the installations that never deliver. The
    # cause it names is already on the agent row (`mark_run_failed`), so the row
    # needs no second write.
    logger.error("stale curator watchdog: %s", report)
    if alert_service.alerts_enabled():
        await alert_service.send_alert(report)
    return len(stale)
