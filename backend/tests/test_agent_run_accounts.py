"""Every resolved run files exactly one account row, and the meter answers in one SELECT.

The question this table exists for is "what did our wall cuts cost this week", and
before it the only answer was a worker-log grep: `agents` keeps one outcome per
agent, so the tenth skip of a night erases the first nine. Two failure directions
matter here, and they are opposite:

* a resolve that files no row makes the meter understate the week, which is the
  exact silence this change replaces — so the required-`cost` signatures are tested
  as a refusal, not just the happy path;
* a meter that writes the shared `agents` row from a busy-defer path would rewrite
  the outcome of a run that is still writing pages — so the untouched shared state
  is asserted beside the row that WAS written.

NULL is a first-class value throughout: every token column ships NULL because
nothing reads the usage object today, and a NULL recorded as a zero would turn "we
do not know" into "this cost nothing" in exactly the aggregate an operator reads.
"""

from __future__ import annotations

import re
from uuid import uuid4

import pytest

from backend.database import get_pool
from backend.services import agent_run_accounts, agent_service, scoped_curation_service
from backend.services.agent_run_accounts import RunAccount
from backend.tasks import agent_schedules

from .conftest import unique_name

# Seeded away from zero so a refund that does not happen, or happens twice, is a
# visible number rather than a NULL.
MONTH_COUNT = 5


@pytest.fixture
async def lane():
    """A scheduled curator lane with a fresh month counter and an empty meter.

    The meter is cleared explicitly rather than trusted to be empty: the lane is
    one agent, and one stray row from a previous resolve in this same test would
    read as the outcome under test.
    """
    user_id = uuid4()
    email = f"{unique_name('acct')}@example.com"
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
    await get_pool().execute("DELETE FROM agent_run_accounts WHERE agent_id = $1", agent["id"])
    return await agent_service.get_agent_by_id(agent["id"])


async def _accounts(agent_id) -> list[dict]:
    rows = await get_pool().fetch(
        "SELECT lane, outcome, reason, wall_seconds, characters_handed, characters_read, "
        "input_tokens, output_tokens, cut, committed, estimated "
        "FROM agent_run_accounts WHERE agent_id = $1 ORDER BY id",
        agent_id,
    )
    return [dict(row) for row in rows]


async def _meter(agent_id) -> dict:
    return dict(
        await get_pool().fetchrow(
            "SELECT last_run_outcome, month_run_count FROM agents WHERE id = $1", agent_id
        )
    )


# --- one row per outcome, and no way to resolve without filing one ---


@pytest.mark.asyncio
async def test_each_resolve_files_exactly_one_row_naming_its_outcome(lane):
    """The three resolvers, one row each, in the order they happened.

    `outcome` is not a field a caller can put on the account: it is which function
    was called, so a site cannot state `ran` and file it as `skipped`.
    """
    await agent_service.mark_run_succeeded(
        lane["id"],
        cost=RunAccount(
            lane="personal",
            wall_seconds=12.5,
            characters_handed=4000,
            characters_read=3100,
            committed=True,
        ),
    )
    await agent_service.mark_run_failed(
        lane["id"],
        "the wall took this run at 900s",
        cost=RunAccount(lane="personal", reason="ceiling", wall_seconds=900.0, cut=True),
    )
    await agent_service.mark_run_skipped(
        lane["id"],
        "no_changes",
        cost=RunAccount(lane="personal", wall_seconds=0.25),
    )

    assert await _accounts(lane["id"]) == [
        {
            "lane": "personal",
            "outcome": "ran",
            "reason": None,
            "wall_seconds": 12.5,
            "characters_handed": 4000,
            "characters_read": 3100,
            "input_tokens": None,
            "output_tokens": None,
            "cut": False,
            "committed": True,
            "estimated": False,
        },
        {
            "lane": "personal",
            "outcome": "failed",
            "reason": "ceiling",
            "wall_seconds": 900.0,
            "characters_handed": None,
            "characters_read": None,
            "input_tokens": None,
            "output_tokens": None,
            "cut": True,
            "committed": None,
            "estimated": False,
        },
        {
            "lane": "personal",
            "outcome": "skipped",
            # The gate word arrives from `mark_run_skipped`'s own `reason`, the single
            # place that already defines what a gate word becomes. `committed` stays
            # NULL because no skip site looked: the writer substitutes nothing.
            "reason": "no_changes",
            "wall_seconds": 0.25,
            "characters_handed": None,
            "characters_read": None,
            "input_tokens": None,
            "output_tokens": None,
            "cut": False,
            "committed": None,
            "estimated": False,
        },
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("by_user", "reason", "cut"),
    [(False, "ceiling", True), (True, "stopped", False)],
    ids=["wall-cut", "operator-stop"],
)
async def test_a_ceiling_names_its_reason_from_the_exception_and_not_from_the_site(
    lane, by_user, reason, cut
):
    """AC1's two failure shapes, decided by the exception that carried them.

    `RunCeilingExceeded` speaks both a wall cut and a human stop, and the whole
    difference between them is what an operator reads as the price of the wall: the
    seconds a person abandoned are not the seconds the wall took. The branch lives in
    one helper because four resolve sites need the same answer, so the helper is what
    gets driven here — a site that hand-built its account would only test the test.
    """
    from backend.services import sprite_agent_service

    cost = agent_schedules._failed_cost(
        "personal",
        sprite_agent_service.RunCeilingExceeded("the wall took this run", by_user=by_user),
        870.0,
        characters_handed=4000,
    )
    await agent_service.mark_run_failed(lane["id"], "the wall took this run", cost=cost)

    assert [(row["outcome"], row["reason"], row["cut"]) for row in await _accounts(lane["id"])] == [
        ("failed", reason, cut)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("gate", ["credits", "no_credential", "no_changes"])
async def test_each_scheduler_gate_keeps_its_own_gate_word_in_the_meter(lane, gate):
    """AC1's three skip shapes, each one row and each keeping its word.

    A meter that flattened every gate skip to one reason would still answer "how many
    seconds did the scheduler spend refusing" but could no longer answer the next
    question, which is the useful one: which gate was refusing. The agent row's
    `skipped_{gate}` spelling is asserted alongside the meter's bare word because
    `mark_run_skipped` is the one author of both.
    """
    await agent_service.mark_run_skipped(
        lane["id"], gate, cost=RunAccount(lane="personal", wall_seconds=0.5)
    )

    assert [(row["outcome"], row["reason"]) for row in await _accounts(lane["id"])] == [
        ("skipped", gate)
    ]
    assert (
        await get_pool().fetchval("SELECT last_run_outcome FROM agents WHERE id = $1", lane["id"])
        == f"skipped_{gate}"
    )


@pytest.mark.asyncio
async def test_a_resolver_refuses_an_unmeasured_cost_rather_than_filing_a_blank(lane):
    """A non-estimated row without its wall seconds is refused by name.

    This is the writer's own gate, and the reason the required-`cost` signature is
    not enough on its own: a caller can hand over a present-but-empty account, and
    an aggregate that silently omits those rows understates the week in exactly the
    way a missing meter did.
    """
    before = await _accounts(lane["id"])

    with pytest.raises(ValueError, match="personal"):
        await agent_run_accounts.record(lane["id"], "ran", RunAccount(lane="personal"))

    assert await _accounts(lane["id"]) == before


@pytest.mark.asyncio
async def test_the_skip_gate_word_is_not_said_twice(lane):
    """A site that also wrote its own reason on the account is refused.

    `mark_run_skipped(agent_id, reason, cost=...)` already names the gate once, and
    it is the function that turns that word into `skipped_{reason}`. Letting a
    second copy ride on the account would put two sources in charge of one fact and
    let them disagree quietly.
    """
    with pytest.raises(ValueError, match="gate word"):
        await agent_service.mark_run_skipped(
            lane["id"],
            "credits",
            cost=RunAccount(lane="personal", reason="no_credential", wall_seconds=0.1),
        )


# --- the busy paths: the meter learns about the tick, the shared row does not ---


@pytest.mark.asyncio
async def test_a_busy_curator_dispatch_files_its_meter_and_touches_no_shared_state(lane):
    """AC (b): a declined tick is counted without rewriting a run in flight's state.

    The shared `agents` row is one slot per agent, and the dispatch that is still
    running owns its resolution. The meter is append-only per dispatch, so the
    overlap is a fact about THIS tick and lands here and nowhere else.
    """
    await get_pool().execute(
        "UPDATE agents SET last_run_outcome = 'started', month_run_count = $2 WHERE id = $1",
        lane["id"],
        MONTH_COUNT,
    )

    await agent_schedules._skip_busy_curator(
        lane["id"],
        metered=True,
        cost=RunAccount(lane="personal", reason="already_running", wall_seconds=0.4),
    )

    assert await _meter(lane["id"]) == {
        "last_run_outcome": "started",
        "month_run_count": MONTH_COUNT - 1,
    }
    assert await _accounts(lane["id"]) == [
        {
            "lane": "personal",
            "outcome": "skipped",
            "reason": "already_running",
            "wall_seconds": 0.4,
            "characters_handed": None,
            "characters_read": None,
            "input_tokens": None,
            "output_tokens": None,
            "cut": False,
            "committed": None,
            "estimated": False,
        }
    ]


@pytest.mark.asyncio
async def test_an_unmetered_busy_dispatch_files_its_meter_row_too(lane):
    """`metered=False` answers the allowance question, never the accounting one.

    A catch-up pass costs the platform nothing and still burns wall seconds, so its
    declined tick owes the meter the same row a metered one owes it. Refunding is
    the only thing the flag switches.
    """
    await agent_schedules._skip_busy_curator(
        lane["id"],
        metered=False,
        cost=RunAccount(lane="personal", reason="already_running", wall_seconds=0.2),
    )

    rows = await _accounts(lane["id"])
    assert [(row["outcome"], row["reason"]) for row in rows] == [("skipped", "already_running")]
    assert await _meter(lane["id"]) == {
        "last_run_outcome": None,
        "month_run_count": MONTH_COUNT,
    }


@pytest.mark.asyncio
async def test_the_personal_deferral_files_its_row_without_running(lane, monkeypatch):
    """The personal lane's own busy path, driven end to end.

    `_run_curator_now`'s `TurnInProgress` branch is reached by holding the lane lock
    the dispatch tries to take, so this is the real dispatch rather than a call of
    the recording line: the test proves the deferral itself files the row.
    """
    from backend.services import sprite_agent_service

    held = monkeypatch

    class _Held:
        async def __aenter__(self):
            raise sprite_agent_service.TurnInProgress("a run is in flight")

        async def __aexit__(self, *exc):
            return False

    held.setattr(agent_schedules, "_run_lock", lambda *a, **k: _Held())

    await agent_schedules._run_curator_now(lane["id"], metered=True)

    assert [(row["outcome"], row["reason"]) for row in await _accounts(lane["id"])] == [
        ("skipped", "already_running")
    ]
    assert await _meter(lane["id"]) == {
        "last_run_outcome": None,
        "month_run_count": MONTH_COUNT,
    }


# --- the sweeper files estimates, and says so ---


@pytest.mark.asyncio
async def test_the_sweeper_files_an_estimated_row_with_no_measurements(lane):
    """AC (e): the sweeper is the only resolver that can state no measurement.

    It flips a lane it never dispatched, so it cannot know what that run was shown
    or how long it ran. `estimated = true` is the row's own admission, and every
    measurement on it is NULL rather than a zero the sweeper never measured.
    """
    await get_pool().execute(
        "UPDATE agents SET last_run_outcome = 'started', last_run_at = now() - interval '60 seconds' "
        "WHERE id = $1",
        lane["id"],
    )

    flipped = await agent_service.resolve_started_runs([lane["id"]], "run aborted", metered=True)

    assert [str(row["id"]) for row in flipped] == [str(lane["id"])]
    assert await _accounts(lane["id"]) == [
        {
            "lane": "personal",
            "outcome": "failed",
            "reason": "unresolved",
            "wall_seconds": None,
            "characters_handed": None,
            "characters_read": None,
            "input_tokens": None,
            "output_tokens": None,
            # NULL, not false: the sweep cannot tell a cut from a crash by looking at
            # a row that stopped answering.
            "cut": None,
            "committed": None,
            "estimated": True,
        }
    ]
    # The row is an estimate about a run, not about the aggregate: a lane the
    # sweeper flips twice would be two rows, and neither may be read as measured.
    assert await agent_service.resolve_started_runs([lane["id"]], "run aborted", metered=True) == []
    assert len(await _accounts(lane["id"])) == 1


# --- the lane is one decision, spelled once ---


@pytest.mark.asyncio
async def test_the_lane_case_is_the_same_sql_the_code_decides_with(pool):
    """AC (g): the SQL `CASE` and `workspace_for_agent` never disagree.

    The sweeper has to name the lane inside its own UPDATE, and the backfill had to
    classify rows that predate the table. Both spell the decision in SQL; only
    `workspace_for_agent` was ever tested. A divergence would put every run of one
    lane into another lane's cost line, silently, forever.
    """
    created = []
    for tag, is_curator, folder, scoped in (
        ("personal", True, False, False),
        ("folder", True, True, False),
        ("scoped", True, False, True),
        ("sprite", False, False, False),
        ("scoped_sprite", False, False, True),
    ):
        user_id = uuid4()
        email = f"{unique_name('lane')}@example.com"
        await get_pool().execute(
            "INSERT INTO users (id, name, display_name) VALUES ($1, $2, $2)", user_id, email
        )
        created.append(user_id)
        wiki = None
        if folder:
            # `agents.curator_folder_id` points at a SESSION folder, while a
            # workspace's External wiki points at a plain `folders` row — the two
            # lanes hang off two different tables, and the lane decision reads both.
            wiki = await get_pool().fetchval(
                "INSERT INTO session_folders (name, slug, owner_user_id) "
                "VALUES ($1, $2, $3) RETURNING id",
                f"wiki-{tag}-{uuid4().hex[:6]}",
                f"wiki-{tag}-{uuid4().hex[:6]}",
                user_id,
            )
        if scoped:
            shared_wiki = await get_pool().fetchval(
                "INSERT INTO folders (name, owner_user_id, created_by) "
                "VALUES ($1, $2, $2) RETURNING id",
                f"ext-{tag}-{uuid4().hex[:6]}",
                user_id,
            )
            await get_pool().execute(
                "INSERT INTO workspaces (name, scope_user_id, created_by, external_wiki_folder_id) "
                "VALUES ($1, $2, $2, $3)",
                f"ws-{tag}-{uuid4().hex[:6]}",
                user_id,
                shared_wiki,
            )
        if is_curator:
            agent = await agent_service.get_or_create_curator(user_id)
            if folder:
                await get_pool().execute(
                    "UPDATE agents SET curator_folder_id = $2 WHERE id = $1", agent["id"], wiki
                )
        else:
            agent = await agent_service.create_agent(
                user_id,
                {"name": f"sprite {tag}", "run_mode": "scheduled", "schedule_cron": "0 3 * * *"},
            )
        created.append(agent["id"])

    # No alias: `LANE_CASE` names `agents.user_id` outright, which is the one form
    # that reads identically here and in the migration's frozen copy of it.
    rows = await get_pool().fetch(
        f"SELECT id, is_curator, curator_folder_id, {agent_run_accounts.LANE_CASE} AS lane "
        "FROM agents ORDER BY created_at, id"
    )
    for row in rows:
        agent = await agent_service.get_agent_by_id(row["id"])
        workspace = await scoped_curation_service.workspace_for_agent(agent)
        assert row["lane"] == agent_run_accounts.lane_of(
            workspace=workspace, is_curator=bool(agent["is_curator"])
        ), f"lane SQL and Python disagree for agent {agent['id']} ({agent['name']})"


# --- NULL is not zero, in the table and in the answer ---


@pytest.mark.asyncio
async def test_a_null_and_a_zero_stay_two_different_answers_in_the_aggregate(lane):
    """AC (d): "not captured" and "cost nothing" cannot collapse into each other.

    A zero the writer never measured would be indistinguishable from a real free
    run, and an operator reading a week of zeros would conclude the wall cuts were
    free. The aggregate therefore counts them apart as well as storing them apart.
    """
    await agent_run_accounts.record(
        lane["id"],
        "ran",
        RunAccount(lane="personal", wall_seconds=10.0, characters_handed=0, characters_read=0),
    )
    await agent_run_accounts.record(
        lane["id"],
        "ran",
        RunAccount(lane="personal", wall_seconds=20.0, committed=True),
    )

    stored = await get_pool().fetch(
        "SELECT characters_handed, characters_read FROM agent_run_accounts "
        "WHERE agent_id = $1 ORDER BY id",
        lane["id"],
    )
    assert [dict(row) for row in stored] == [
        {"characters_handed": 0, "characters_read": 0},
        {"characters_handed": None, "characters_read": None},
    ]

    weeks = await agent_run_accounts.weekly_cost(weeks=1)
    row = next(entry for entry in weeks if entry["lane"] == "personal")
    # `sum()` of a group holding one zero and one unknown is 0, and the number of
    # unknowns rides beside it so the 0 is never read as a full account.
    assert row["characters_handed"] == 0
    assert row["characters_handed_missing"] == 1
    assert row["characters_read_missing"] == 1
    assert row["input_tokens_missing"] == 2
    assert row["runs"] == 2


@pytest.mark.asyncio
async def test_only_the_two_bookkeeping_columns_carry_a_database_default(pool):
    """AC (c): the schema cannot invent a fact the writer did not supply.

    A `DEFAULT 0` on any measurement column would turn a missing fact into a free
    one inside the database, where no Python test can see it. `id` and `observed_at`
    are the only two columns allowed to fill themselves in, and this reads the
    catalog rather than the migration file so a later edit cannot drift.
    """
    rows = await get_pool().fetch(
        "SELECT column_name, column_default FROM information_schema.columns "
        "WHERE table_name = 'agent_run_accounts' AND column_default IS NOT NULL "
        "ORDER BY column_name"
    )

    assert sorted(row["column_name"] for row in rows) == ["id", "observed_at"]


@pytest.mark.asyncio
async def test_a_negative_measurement_is_refused_by_the_database(lane):
    """The `>= 0` checks are load-bearing, not decoration.

    A negative wall would subtract from a week's total, which is worse than a
    missing one: it makes the week look cheaper than the sum of its runs.
    """
    with pytest.raises(Exception, match="wall_seconds"):
        await get_pool().execute(
            "INSERT INTO agent_run_accounts (agent_id, lane, outcome, wall_seconds, estimated) "
            "VALUES ($1, 'personal', 'ran', -1, false)",
            lane["id"],
        )


# --- the weekly answer is one SELECT, and stays one ---


class _CountingPool:
    """Counts statements and their text, answering nothing.

    Patched over `agent_run_accounts.get_pool` — the name the module imported — so
    the counting happens at the call the module actually makes.
    """

    def __init__(self, conn):
        self._conn = conn

    def fetch(self, statement, *args):
        return self._conn.fetch(statement, *args)


class _CountingConn:
    def __init__(self):
        self.statements: list[str] = []

    async def fetch(self, statement, *args):
        self.statements.append(statement)
        return []


@pytest.mark.asyncio
async def test_the_weekly_question_is_one_statement_reading_one_from(monkeypatch):
    """AC (f): the aggregate is a single SELECT, not a statement per group.

    Asserted as text rather than counted at the database: a version that looped per
    week, or per lane, would answer correctly and quietly cost N round-trips on the
    one question an operator is most likely to ask interactively.
    """
    conn = _CountingConn()
    monkeypatch.setattr(agent_run_accounts, "get_pool", lambda: _CountingPool(conn))

    await agent_run_accounts.weekly_cost(weeks=8)

    assert len(conn.statements) == 1
    statement = conn.statements[0]
    assert len(re.findall(r"\bFROM\b", statement, re.IGNORECASE)) == 1


def test_the_weekly_sql_is_the_query_the_helper_runs():
    """One statement text, shared by the helper and by anyone else asking.

    `WEEKLY_COST_SQL` is public so the answer is not a private detail of one
    function: the script and any later surface must ask the identical question, and
    a second hand-written copy is where they would drift.
    """
    assert agent_run_accounts.WEEKLY_COST_SQL.count("GROUP BY") == 1
    assert "agent_run_accounts" in agent_run_accounts.WEEKLY_COST_SQL
    assert "input_tokens" in agent_run_accounts.WEEKLY_COST_SQL


# --- the writer's own contract, without a database ---


def test_the_lane_is_decided_by_the_two_facts_and_nothing_else():
    """`lane_of` is a total function of exactly its two inputs.

    A non-curator never reaches the scoped answer, with a workspace named or not:
    `workspace_for_agent` answers None for a non-curator before it looks at any
    workspace, and the SQL asks `NOT is_curator` first for the same reason. A sprite
    whose owner activated a workspace is still the agent lane, which is the one way
    this decision could be got wrong silently.

    `part` is not derivable from either fact — being a part is a property of one
    dispatch, not of an agent — which is why it is a legal lane the helper never
    returns and the part body states outright.
    """
    assert agent_run_accounts.lane_of(workspace=None, is_curator=True) == "personal"
    assert agent_run_accounts.lane_of(workspace=None, is_curator=False) == "agent"
    assert agent_run_accounts.lane_of(workspace={"id": uuid4()}, is_curator=True) == "scoped"
    assert agent_run_accounts.lane_of(workspace={"id": uuid4()}, is_curator=False) == "agent"


@pytest.mark.asyncio
async def test_an_estimate_is_written_without_its_wall_where_a_measurement_would_be_refused(
    lane,
):
    """The exemption, exercised through the writer rather than restated in Python.

    The same missing `wall_seconds` is a refusal on an estimated row and a write on
    a measured one, and both halves have to hold: the flag is the sweeper's honest
    admission, not a general licence to file blanks.
    """
    await agent_run_accounts.record(lane["id"], "failed", RunAccount(lane="part", estimated=True))

    rows = await get_pool().fetch(
        "SELECT lane, wall_seconds, estimated FROM agent_run_accounts WHERE agent_id = $1",
        lane["id"],
    )
    assert [dict(row) for row in rows] == [
        {"lane": "part", "wall_seconds": None, "estimated": True}
    ]
