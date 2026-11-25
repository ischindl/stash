"""Discard every curator pass sample taken before a personal row priced only its read.

Two facts force this migration's shape, and together they rule out any repair that keeps a
row of the old window.

The first is the table. `curator_pass_samples` carries `calibration_key`, `characters`,
`seconds`, `seconds_per_character` and `observed_at`, and nothing else — no session id, no
lane, no run stamp. A row that filed a committed personal pass's WHOLE wall (the digest turn
and the wiki writer's turn together) is therefore byte-indistinguishable, in here, from a row
that filed only the phase the character grant pays for. Nothing in the table can tell the
mixed-unit row from the honest one, so nothing in the table can keep the honest half of the
window and drop the other.

The second is `curator_calibration.price`, which answers the MAXIMUM of the last
`SAMPLE_WINDOW` rows of a key. One surviving mixed row is decisive for its whole window: the
lane keeps the dear, wrong rate until twelve honest passes age it out. Purging row by row
would leave that defect running in whichever mixed row the purge could not name, and no
column exists to name it by.

What is discarded is derived telemetry, not user data: every row is one pass's own arithmetic,
and the pass behind it stands in `agents` and `history_events` regardless. An empty window
already has a documented answer, which is `SEED_SECONDS_PER_CHARACTER`. The cost is therefore
one pass priced at the seed — 0.12 s per character for `local:internal`, dearer than the
0.06-0.11 band its own honest rows measured, so the direction of that single-pass failure is a
smaller grant, never a runaway one.

Revision ID: 0277
Revises: 0276
"""

from alembic import op

revision = "0277"
down_revision = "0276"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DELETE FROM curator_pass_samples")


def downgrade() -> None:
    # No-op, and it cannot be otherwise: the deleted rows were the only copy of what those
    # passes measured, and this migration carries no backup of them. Restoring the window
    # would mean re-running the passes, which is not something a downgrade can do.
    pass
