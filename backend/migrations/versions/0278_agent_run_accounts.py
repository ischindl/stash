"""Meter what a scheduled run cost, in its own row, instead of in the worker's log.

The question this answers is one an operator asks out loud: "what did our wall cuts
cost this week?" It is asked in logs today, because the product records what a run
DECIDED (`agents.last_run_outcome`) and never what it COST. Measured on the founder
stack on 2026-11-23: no run table exists for these lanes, the outcomes are four
columns on the agent row, and every `*token*` column in the schema is an access key
rather than a meter. So the price of a wasted pass was recoverable only by grepping
`stash-heavy-worker-1` inside whatever log window had not rotated, which makes the
answer unreproducible the next day. One example day sat in three calibration samples
and four `failed` lines of 870 wall seconds with zero commits, and nothing on the
board said so.

What a row may claim, and no more: which dispatch resolved, on which lane, with
which outcome and reason, how many wall seconds it spent, how many characters it was
handed and how many it was actually shown, what the provider reported in tokens when
it reported anything, and whether the pass committed. `outcome` is written by the
resolve function that files the row, never by the cost object passed to it, so a
failure path cannot author a `ran` row.

No measurement column carries a database default, and none carries a `> 0` check. The
default is the exact thing this table exists to avoid: a forgotten field becomes a
substituted value, and `DEFAULT 0` on a token column would make "the endpoint told us
nothing" indistinguishable from "the endpoint billed nothing" - which is the intake's
own acceptance criterion. `0` is a reading and NULL is the absence of one, and both
must be storable. The check is `>= 0` rather than `> 0` because a zero character count
is a real reading this lane already produces: `_sample_personal_pass` guards
`characters <= 0` on the calibration path, so a pass can reach a resolve having read
nothing, and a `> 0` check would raise inside `mark_run_succeeded` AFTER a committed
pass had already written its pages.

`estimated` is a column and not a reason word, because an estimate must never be
summable into a bill. An estimated row carries no measurement at all - not a zero and
not a guess - and the weekly aggregation groups on it rather than filtering on it, so
an estimate stays visible and stays separate. This migration's own backfill rows are
exactly those: the honest statement about a pass from 2026-09 is which outcome it was
and when it happened, and nothing else.

The backfill copies what `agents.last_run_*` already holds and admits it is an
estimate. Rows whose outcome is `started`, and rows that never ran, are NOT carried:
a lane still mid-flight has no resolution to bill, and the stranded-run sweep files
its own row the moment it resolves one. The `lane` on a carried row is derived from
what the agent row says NOW, which is one more reason the copy is an estimate - a pass
from before a curator's folder was created ran on the lane its row does not name.

There is no foreign key on `agent_id`, deliberately. A cost history that cascaded
away with its curator row would answer no question, and this table's whole subject is
history: the curator a founder deleted last spring is precisely the row an operator
asks about.

`agents.last_run_at`, `last_run_outcome` and `last_run_error` keep the job they have
today - the lane's CURRENT state, read by the API and by the stale-run watchdogs - and
gain no accounting reader. The copy is how the old outcomes get carried forward, not a
reason to read them as a cost history.

Revision ID: 0278
Revises: 0277
"""

from alembic import op

revision = "0278"
down_revision = "0277"
branch_labels = None
depends_on = None

# The lane a row belongs to, spelled once. It mirrors
# `scoped_curation_service.workspace_for_agent`'s own predicate: a non-curator is
# neither wiki lane, a folder-scoped curator has no External wiki to fold into, and a
# curator is scoped exactly when its owner's account has activated a workspace with an
# External wiki folder. `backend/tests/test_agent_run_accounts.py` pins this against
# `lane_of`, the Python half of the same rule.
#
# A migration is a frozen snapshot, so this is a COPY of `agent_run_accounts.LANE_CASE`
# rather than an import of it; the text is kept identical on purpose so the two can be
# diffed by eye. `agents` is named rather than aliased for that reason.
_LANE_CASE = """CASE
            WHEN NOT is_curator THEN 'agent'
            WHEN curator_folder_id IS NOT NULL THEN 'personal'
            WHEN EXISTS (
                SELECT 1 FROM workspaces w
                WHERE w.scope_user_id = agents.user_id
                  AND w.external_wiki_folder_id IS NOT NULL
            ) THEN 'scoped'
            ELSE 'personal'
        END"""


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE agent_run_accounts (
            id bigserial PRIMARY KEY,
            agent_id uuid NOT NULL,
            lane text NOT NULL CHECK (lane IN ('personal', 'scoped', 'part', 'agent')),
            outcome text NOT NULL CHECK (outcome IN ('ran', 'failed', 'skipped')),
            reason text,
            wall_seconds double precision CHECK (wall_seconds >= 0),
            characters_handed integer CHECK (characters_handed >= 0),
            characters_read integer CHECK (characters_read >= 0),
            input_tokens bigint CHECK (input_tokens >= 0),
            output_tokens bigint CHECK (output_tokens >= 0),
            cut boolean,
            committed boolean,
            estimated boolean NOT NULL,
            observed_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    # One index, because there is one way in: roughly one row per dispatch, read
    # newest-first over a week at a time.
    op.execute("CREATE INDEX agent_run_accounts_recent ON agent_run_accounts (observed_at DESC)")

    # Carry the outcomes that already exist, as declared estimates. `last_run_at`
    # becomes `observed_at` so the week bucket is the week the run happened rather
    # than the week this migration ran. The gate word is stripped by prefix rather
    # than by pattern: PostgreSQL's `LIKE` knows only `%` and `_`, so `[_]` is a
    # literal three-character bracket and a `LIKE 'skipped[_]%'` guard matches no row
    # at all — measured on the 16.15 this migration runs against, where
    # `'skipped_credits' LIKE 'skipped[_]%'` is false. `left(...) = 'skipped_'` is
    # exact, and the bare `_` wildcard is not used anywhere here because it would
    # also match an outcome no CHECK allows.
    op.execute(
        f"""
        INSERT INTO agent_run_accounts
            (agent_id, lane, outcome, reason, wall_seconds, characters_handed,
             characters_read, input_tokens, output_tokens, cut, committed, estimated,
             observed_at)
        SELECT agents.id,
               {_LANE_CASE},
               CASE
                   WHEN agents.last_run_outcome IN ('ran', 'failed') THEN agents.last_run_outcome
                   ELSE 'skipped'
               END,
               CASE
                   WHEN left(agents.last_run_outcome, 8) = 'skipped_'
                   THEN substring(agents.last_run_outcome from 9)
               END,
               NULL, NULL, NULL, NULL, NULL, NULL, NULL,
               true,
               agents.last_run_at
        FROM agents
        WHERE agents.last_run_at IS NOT NULL
          AND agents.last_run_outcome IS NOT NULL
          AND agents.last_run_outcome <> 'started'
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS agent_run_accounts_recent")
    op.execute("DROP TABLE IF EXISTS agent_run_accounts")
