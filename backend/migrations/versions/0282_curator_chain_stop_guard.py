"""Name on the curator row which guard last stopped its catch-up chain.

The chain already says why it stopped, in one INFO line per stop in the worker log.
The log rotates, and a chain that died at `no_progress` looked exactly like a chain
that finished: same watermark, same `last_run_outcome='ran'`. The two columns carry
the log's own tokens onto the row, so the Curators page can name the stop instead of
an operator hunting worker logs for it.

Both are nullable with no default and no CHECK. NULL means "no chain decision has
been recorded since a pass of this lane last started" — which is NOT the claim "the
chain is running"; it is the absence of a recorded stop. `mark_run` clears both when
a pass starts, so a shown token is always the current reason and never a scar. The
token vocabulary belongs to the log lines in `tasks.agent_schedules`; a CHECK here
would be a second place that vocabulary is written down and would refuse a new token
at the database instead of at the guard.

Revision ID: 0282
Revises: 0281
"""

from alembic import op

revision = "0282"
down_revision = "0281"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE agents ADD COLUMN chain_stop_guard text")
    op.execute("ALTER TABLE agents ADD COLUMN chain_stop_at timestamptz")


def downgrade() -> None:
    op.execute("ALTER TABLE agents DROP COLUMN chain_stop_at")
    op.execute("ALTER TABLE agents DROP COLUMN chain_stop_guard")
