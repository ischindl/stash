"""Migration 0278 builds the meter and carries history into it as estimates.

The table is new, so the migration has two jobs that fail in opposite directions:
build nothing and every resolve after boot dies on a missing relation; backfill a
*measurement* and the first week of history reports figures nobody ever measured,
which is the invention the `estimated` flag exists to make impossible.

So the test seeds every shape `agents.last_run_*` can hold — a run that ran, one
that failed, each designed skip, a lane stranded at `started`, an agent that never
dispatched, and one agent per lane — and asserts all three halves against the
migration's own `upgrade()`: the resolved rows arrive declared as estimates with
every measurement NULL, the two shapes that describe no finished dispatch are
absent rather than guessed at, and each row lands in the lane the live code would
put its agent in.

The lane half is the sharper risk. A migration is a frozen snapshot and so keeps
its own copy of the lane `CASE`; a copy that drifted from
`agent_run_accounts.LANE_CASE` would file a whole week of scoped and folder and
sprite runs under one wrong lane, and nothing would fail.
"""

from __future__ import annotations

import importlib
import os
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from backend.tests.migration_ids import module_for_slug

from .conftest import unique_name

MIGRATION = module_for_slug("agent_run_accounts")

# The instant the historical run resolved. `agents` has no clock of its own beyond
# `last_run_at`, so this is the only date a backfilled row can honestly carry.
_RUN_AT = datetime(2026, 11, 15, 9, 30, tzinfo=UTC)

# The measurement columns, every one of them: a backfill may not invent any of these.
_MEASUREMENTS = (
    "wall_seconds",
    "characters_handed",
    "characters_read",
    "input_tokens",
    "output_tokens",
    "cut",
    "committed",
)


def _insert(conn, statement, **params):
    return conn.execute(text(statement), params).scalar_one()


def _add(conn, statement, **params):
    """A seed INSERT that returns nothing, kept apart from `_insert` on purpose:
    `_insert` calls `scalar_one()`, and running a statement with no `RETURNING`
    through it fails as a closed result rather than as what it is.
    """
    conn.execute(text(statement), params)


def _agent(
    conn,
    owner,
    *,
    name,
    outcome,
    error=None,
    ran_at=_RUN_AT,
    is_curator=True,
    folder=None,
):
    """One `agents` row in exactly one historical run state.

    Only the columns the backfill reads are stated; the rest take their table
    defaults, so a later widening of `agents` cannot quietly change this seed.
    """
    return _insert(
        conn,
        "INSERT INTO agents (user_id, name, is_curator, run_mode, schedule_cron, "
        "curator_folder_id, last_run_at, last_run_outcome, last_run_error) "
        "VALUES (:owner, :name, :is_curator, 'scheduled', '0 3 * * *', :folder, :ran_at, "
        ":outcome, :error) RETURNING id",
        owner=owner,
        name=name,
        is_curator=is_curator,
        folder=folder,
        ran_at=ran_at,
        outcome=outcome,
        error=error,
    )


def _seed_world(conn) -> None:
    """Every historical outcome and every lane, named by the agent's own name.

    `started` and NULL are not history: one names a run still in flight and the
    other an agent that never ticked, and neither may arrive as a row.
    """
    personal = _insert(
        conn,
        "INSERT INTO users (name, display_name) VALUES (:name, 'Meter owner') RETURNING id",
        name=unique_name("meter-owner"),
    )
    scoped_owner = _insert(
        conn,
        "INSERT INTO users (name, display_name) VALUES (:name, 'Scoped owner') RETURNING id",
        name=unique_name("scoped-owner"),
    )
    external_wiki = _insert(
        conn,
        "INSERT INTO folders (name, owner_user_id, created_by) "
        "VALUES (:name, :owner, :owner) RETURNING id",
        name=f"external-{unique_name('wiki')}",
        owner=scoped_owner,
    )
    _add(
        conn,
        "INSERT INTO workspaces (name, scope_user_id, created_by, external_wiki_folder_id) "
        "VALUES (:name, :owner, :owner, :wiki)",
        name=f"ws-{unique_name('ws')}",
        owner=scoped_owner,
        wiki=external_wiki,
    )
    # A folder-scoped curator hangs off a SESSION folder, which is a different table
    # from the External wiki above. The lane decision reads both, so the seed has to
    # hold both or the `personal` answer for a folder lane proves nothing. `slug` is
    # unique, so the name carries the same random suffix rather than a second one.
    folder_name = f"folder-{unique_name('folder')}"
    folder_wiki = _insert(
        conn,
        "INSERT INTO session_folders (name, slug, owner_user_id) "
        "VALUES (:name, :slug, :owner) RETURNING id",
        name=f"folder wiki {folder_name}",
        slug=folder_name,
        owner=personal,
    )

    _agent(conn, personal, name="ran lane", outcome="ran")
    _agent(conn, personal, name="failed lane", outcome="failed", error="the wall took this run")
    # Each designed skip keeps its gate word inside the outcome and nothing in the
    # error column — the error column is NULL by design for a skip, so the outcome
    # is the only place the backfill can find the word.
    _agent(conn, personal, name="credits lane", outcome="skipped_credits")
    _agent(conn, personal, name="idle lane", outcome="skipped_no_changes")
    _agent(conn, personal, name="no-model lane", outcome="skipped_no_credential")
    _agent(conn, personal, name="busy lane", outcome="skipped_already_running", folder=folder_wiki)
    _agent(conn, personal, name="in flight", outcome="started")
    _agent(conn, personal, name="never dispatched", outcome=None, ran_at=None)
    _agent(conn, personal, name="sprite agent", outcome="ran", is_curator=False)
    _agent(conn, scoped_owner, name="scoped lane", outcome="ran")


def _run_upgrade(conn) -> None:
    """The migration's real `upgrade()`, on the path `alembic upgrade head` takes."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = importlib.import_module(MIGRATION)
    with Operations.context(MigrationContext.configure(conn)):
        migration.upgrade()


async def _rolled_back(work) -> None:
    """Run `work(sync_connection)` and put every byte back afterwards.

    The meter table is dropped inside the transaction, so the boot-time schema the
    rest of the suite depends on is exactly as it was found.
    """
    engine = create_async_engine(
        os.environ["TEST_DATABASE_URL"].replace("postgresql://", "postgresql+asyncpg://", 1)
    )
    try:
        async with engine.connect() as conn:
            transaction = await conn.begin()
            await conn.run_sync(work)
            await transaction.rollback()
    finally:
        await engine.dispose()


def _meter(conn) -> dict:
    """Every backfilled row, keyed by the agent's name rather than a uuid."""
    rows = conn.execute(
        text(
            "SELECT a.name AS agent, r.lane, r.outcome, r.reason, r.estimated, "
            "r.wall_seconds, r.characters_handed, r.characters_read, r.input_tokens, "
            "r.output_tokens, r.cut, r.committed, r.observed_at "
            "FROM agent_run_accounts r JOIN agents a ON a.id = r.agent_id ORDER BY a.name"
        )
    ).mappings()
    return {row["agent"]: dict(row) for row in rows}


def _prepare(conn) -> None:
    """Reach the state a real deployment is in: history present, meter absent."""
    conn.execute(text("DROP TABLE IF EXISTS agent_run_accounts CASCADE"))
    _seed_world(conn)


@pytest.mark.asyncio
async def test_resolved_history_arrives_declared_an_estimate():
    """AC: history is carried forward, and it says it is history.

    Both halves at once: dropping the resolved rows loses the history the intake
    asked for, and carrying them across with any measurement attached reports a
    number nobody ever took.
    """

    def work(conn):
        _prepare(conn)
        _run_upgrade(conn)
        meter = _meter(conn)

        for name in (
            "ran lane",
            "failed lane",
            "credits lane",
            "idle lane",
            "no-model lane",
            "busy lane",
            "sprite agent",
            "scoped lane",
        ):
            assert name in meter, f"{name} was dropped instead of carried across"
            row = meter[name]
            assert row["estimated"] is True, f"{name}: history presented as a measurement"
            for column in _MEASUREMENTS:
                assert row[column] is None, f"{name}: {column} is an invented measurement"

    await _rolled_back(work)


@pytest.mark.asyncio
async def test_the_outcome_and_the_gate_word_survive_the_carry_over():
    """The three outcomes and a skip's reason, kept losslessly.

    `agents` holds one outcome per agent, so the word a skip stopped at is the only
    surviving trace of why that tick cost nothing. Fold it away and a week of
    allowance-blocked lanes reads exactly like a week of idle ones.
    """

    def work(conn):
        _prepare(conn)
        _run_upgrade(conn)
        meter = _meter(conn)

        assert meter["ran lane"]["outcome"] == "ran"
        assert meter["ran lane"]["reason"] is None
        assert meter["failed lane"]["outcome"] == "failed"
        assert meter["credits lane"]["outcome"] == "skipped"
        assert meter["credits lane"]["reason"] == "credits"
        assert meter["idle lane"]["reason"] == "no_changes"
        assert meter["no-model lane"]["reason"] == "no_credential"
        assert meter["busy lane"]["reason"] == "already_running"

    await _rolled_back(work)


@pytest.mark.asyncio
async def test_a_lane_still_running_or_never_dispatched_contributes_no_row():
    """The two shapes that describe no finished dispatch stay out of the meter.

    `started` names a run in flight that will file its own row when it resolves, and
    NULL names an agent that never ticked. Guessing at either would seat a fabricated
    outcome beside the honest ones, where no reader could tell them apart.
    """

    def work(conn):
        _prepare(conn)
        _run_upgrade(conn)
        meter = _meter(conn)

        assert "in flight" not in meter
        assert "never dispatched" not in meter

    await _rolled_back(work)


@pytest.mark.asyncio
async def test_the_frozen_lane_case_still_answers_like_the_live_one():
    """The migration's copy of the lane `CASE` classifies all four lanes.

    `part` never appears here and must not: being a part is a property of one
    dispatch, never of an `agents` row, so no historical agent can be one.
    """

    def work(conn):
        _prepare(conn)
        _run_upgrade(conn)
        meter = _meter(conn)

        assert meter["ran lane"]["lane"] == "personal"
        assert meter["scoped lane"]["lane"] == "scoped"
        assert meter["busy lane"]["lane"] == "personal", (
            "a folder-scoped curator folds no External wiki, so it is the personal lane"
        )
        assert meter["sprite agent"]["lane"] == "agent"
        assert {row["lane"] for row in meter.values()} == {"personal", "scoped", "agent"}

    await _rolled_back(work)


@pytest.mark.asyncio
async def test_a_backfilled_row_is_stamped_with_the_run_it_came_from():
    """`observed_at` is the historical instant, not the instant of the migration.

    Stamped `now()`, the whole corpus would land in the current week's bucket, and
    the first question an operator asks of this table is which week it happened.
    """

    def work(conn):
        _prepare(conn)
        _run_upgrade(conn)
        meter = _meter(conn)

        assert meter["ran lane"]["observed_at"] == _RUN_AT
        assert meter["credits lane"]["observed_at"] == _RUN_AT

    await _rolled_back(work)


@pytest.mark.asyncio
async def test_a_forced_replay_fails_loudly_rather_than_counting_history_twice():
    """The guard against double-counting is alembic's stamp, and it refuses loudly.

    The statements carry no `IF NOT EXISTS` and no "skip if the table has rows":
    per AGENTS.md a migration does not paper over a state it should not be in.
    What this pins is the failure direction — a forced replay must raise, because a
    replay that quietly succeeded would double every historical row and so double
    the cost line of whichever week held the migration.
    """

    def work(conn):
        _prepare(conn)
        _run_upgrade(conn)
        first = _meter(conn)
        assert first

        # A savepoint, with the failure crossing OUT of it: a refused statement
        # aborts the transaction it ran in, and only an exception that leaves the
        # savepoint rolls back to it. Catching inside would make the context release
        # a savepoint over an aborted transaction, and the test would report the
        # abort instead of the fact it is about — that the meter kept its rows.
        try:
            with conn.begin_nested():
                _run_upgrade(conn)
            raise AssertionError("a forced replay of the migration did not fail")
        except Exception as exc:
            assert "already exists" in str(exc), f"replay failed for another reason: {exc}"

        assert _meter(conn) == first

    await _rolled_back(work)
