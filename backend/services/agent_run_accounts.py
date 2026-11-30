"""What one scheduled run cost, written by the one codepath that resolves its outcome.

The product recorded what a run DECIDED — the outcome stamped on its `agents` row — and
never what it COST, so "what did our wall cuts cost this week?" was a grep over whatever
window of `stash-heavy-worker-1`'s logs had not yet rotated. This module turns that
answer into one append-only row per run resolution, and `weekly_cost` into one SELECT.

This module names no column of the `agents` row and reads that row nowhere: the meter is
the cost history and the outcome stamp is only the lane's current state. The columns
behind that stamp are named where they are written, in `agent_service`, and where the
split is documented for operators, in `docs/running-stash.md`.

**One writer, by construction.** This file holds the only INSERT into
`agent_run_accounts`. Every resolve function in `agent_service` takes a required
`RunAccount`, so a resolve cannot be called unmetered — an accounting gap is a
`TypeError` at the call site rather than a silent hole, and it stays that way when a
fifth resolve path appears. A busy dispatch that deliberately writes nothing to the
`agents` row calls `record()` directly: the `agents` row is one shared per-agent slot
the run in flight owns, while `agent_run_accounts` is per dispatch, so metering the
declined tick writes the meter and leaves the slot to the run that holds it.

**NULL means this lane cannot prove it, and is never written as 0.** No measurement
column carries a database default, and this module substitutes nothing: a field a
call site cannot name stays NULL. A character count of 0 is a real reading (a pass can
commit having been shown nothing) and is stored as 0; a token column is NULL because
no capture seam fills it yet — see below — and an aggregation must be able to tell
those two apart, which is what the sum-over-all-NULL behaviour is for.

**The token columns exist and nothing writes them.** Nothing in the product surfaces a
provider's usage today: the personal and part lanes reach the model through the
harness, whose `message_end` usage block `harness._map_pi` drops, and `llm.Turn`
carries no token field. The three seams a follow-up fills are
`llm._AnthropicRoute.complete`, `llm._chat_turn`, and `_map_pi`'s `message_end`
branch. So `input_tokens IS NULL` on a row written today means "no capture seam", not
"the endpoint is broken", and the local endpoint an operator is actually asking about
would report NULL tokens even once those seams exist.

`estimated` separates an account from an admission. The rows migration 0278 carried in
from the outcome stamp on the `agents` row are estimates, and so is every lane the
stranded-run sweep or the run-escape guard flips: neither was alive to hold a clock, so
all its measurements are NULL rather than invented. `weekly_cost` groups on it and never filters on it, so
an estimate can never be summed into a bill.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

from ..database import get_pool

if TYPE_CHECKING:
    from collections.abc import Sequence

# The lane a row belongs to, spelled once so no call site invents its own ternary and
# no SQL answer drifts from the Python one. It mirrors
# `scoped_curation_service.workspace_for_agent`: a non-curator is neither wiki lane, a
# folder-scoped curator has no External wiki to fold into, and a curator is scoped
# exactly when its owner's account has activated a workspace with an External wiki
# folder. `test_the_lane_case_is_the_same_sql_the_code_decides_with` pins the two
# answers together.
#
# `agents` is referenced by name rather than by alias so this text reads the same in
# the statement that embeds it and in the migration that carries a copy of it; a
# migration is a frozen snapshot and so keeps its own copy.
LANE_CASE = """CASE
            WHEN NOT is_curator THEN 'agent'
            WHEN curator_folder_id IS NOT NULL THEN 'personal'
            WHEN EXISTS (
                SELECT 1 FROM workspaces w
                WHERE w.scope_user_id = agents.user_id
                  AND w.external_wiki_folder_id IS NOT NULL
            ) THEN 'scoped'
            ELSE 'personal'
        END"""


@dataclass(frozen=True)
class RunAccount:
    """What the resolve site can prove about the dispatch it is finishing.

    `lane` is the only required field, and it is required because every question this
    table answers is asked per lane. Everything else is optional in the honest sense:
    `None` means this site never learned the number, and it is stored as NULL rather
    than as a plausible value. `outcome` deliberately has no field here — it names
    which resolve function ran, and a cost object that could claim `ran` would let a
    failure path author a success row.

    `characters_handed` is the grant the pass was PRICED with; `characters_read` is the
    batch it was actually SHOWN. The two differ whenever the feed ends mid-window, and
    `_log_personal_pass` already keeps them apart for the same reason: printing the
    budget as the reading would report work nobody did.

    `cut` is true only for a wall cut. An operator stop shares the
    `RunCeilingExceeded` exception with a wall cut but not the meaning, so it reads
    `cut=false, reason='stopped'`. It defaults to false because every site that
    resolves a run it actually drove can prove that run was not cut; only an estimate
    leaves it NULL, because a sweep that flipped a dead lane never learned how it died.
    """

    lane: str
    reason: str | None = None
    wall_seconds: float | None = None
    characters_handed: int | None = None
    characters_read: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    committed: bool | None = None
    cut: bool | None = False
    estimated: bool = False


def lane_of(*, workspace, is_curator: bool) -> str:
    """The lane word a dispatch writes, from the two facts its site already holds."""
    if not is_curator:
        return "agent"
    return "scoped" if workspace is not None else "personal"


async def record(agent_id: UUID, outcome: str, cost: RunAccount) -> None:
    """Append the one row this dispatch earned.

    `outcome` names the resolve function that called this, never something the cost
    object claims. Callers pass a literal.

    The single guard is the one a call site cannot see it failing its way out of: a
    row that is not declared an estimate has to carry the wall it ran for, because a
    blank wall is exactly the missing meter this card exists to remove. It raises
    rather than defaulting, and the message names the lane whose site is at fault.

    A failure here is allowed to propagate. The account is written AFTER the existing
    outcome statement, so an accounting bug never costs the outcome its row, and per
    AGENTS.md a violated precondition is a crash naming itself rather than a
    substituted value.
    """
    if cost.wall_seconds is None and not cost.estimated:
        raise ValueError(
            f"run account for agent {agent_id} on lane {cost.lane!r} reports outcome "
            f"{outcome!r} with no wall_seconds and estimated=False: a resolve site that "
            "has no clock has to say so with estimated=True, because a silent NULL is "
            "the missing meter this table was built to remove."
        )
    await get_pool().execute(
        """
        INSERT INTO agent_run_accounts
            (agent_id, lane, outcome, reason, wall_seconds, characters_handed,
             characters_read, input_tokens, output_tokens, cut, committed, estimated)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
        """,
        agent_id,
        cost.lane,
        outcome,
        cost.reason,
        cost.wall_seconds,
        cost.characters_handed,
        cost.characters_read,
        cost.input_tokens,
        cost.output_tokens,
        cost.cut,
        cost.committed,
        cost.estimated,
    )


# One statement over one table: the intake's question is "seconds and tokens per
# outcome per week", and that is a GROUP BY rather than a log parse. `sum()` over an
# all-NULL group returns NULL, which is what keeps the null-versus-zero rule alive
# through aggregation instead of quietly reintroducing a zero. `estimated` is a
# grouping key and never a filter, so an estimate stays visible and stays out of the
# measured totals.
#
# Every sum is paired with a `_missing` count, and that pairing is what makes the
# number readable at all: `sum()` SKIPS NULLs, so a week holding one genuine zero and
# nine unknowns sums to 0 and reads as "these runs cost nothing". The missing count
# states how many rows contributed nothing to the figure, so a measured zero and a
# zero with nothing behind it stay two different answers in the answer and not only
# in the table.
WEEKLY_COST_SQL = """
SELECT date_trunc('week', observed_at) AS week,
       lane,
       outcome,
       estimated,
       count(*) AS runs,
       sum(wall_seconds) AS wall_seconds,
       count(*) - count(wall_seconds) AS wall_seconds_missing,
       sum(characters_handed) AS characters_handed,
       count(*) - count(characters_handed) AS characters_handed_missing,
       sum(characters_read) AS characters_read,
       count(*) - count(characters_read) AS characters_read_missing,
       sum(input_tokens) AS input_tokens,
       count(*) - count(input_tokens) AS input_tokens_missing,
       sum(output_tokens) AS output_tokens,
       count(*) - count(output_tokens) AS output_tokens_missing,
       count(*) FILTER (WHERE cut) AS cut_runs,
       count(*) FILTER (WHERE committed) AS committed_runs
FROM agent_run_accounts
WHERE observed_at >= now() - ($1 * interval '1 week')
GROUP BY 1, 2, 3, 4
ORDER BY 1, 2, 3, 4
"""


async def weekly_cost(weeks: int) -> list[dict]:
    """The cost of the last `weeks` weeks, in exactly one statement."""
    rows: Sequence[dict] = await get_pool().fetch(WEEKLY_COST_SQL, weeks)
    return [dict(row) for row in rows]
