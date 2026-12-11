"""The per-pass input clamp becomes a property of the curator, not of the process.

`CURATOR_MAX_PASS_INPUT_CHARS` (default 8192) is one env value shared by every curator
pass on a deployment, so a lane whose model answers cheaply — the founder box's rozvrh
lane at the measured 0.0320 s/char, whose 1410 s wall affords 43,125 characters — is
granted the same 8,192 as every other lane, and the clamp is the binding term everywhere.

The clamp moves onto the curator as `max_pass_input_chars`, NULL meaning "the deployment
default applies", so every row that exists today keeps running exactly as it runs now
and no backfill is needed.

NULL is the whole default and it is deliberate, on the 0271 precedent: a sentinel (0,
-1, a copy of 8192) would put the deployment number into row data, and the number would
then stop tracking the deployment that set it.

The CHECK is the fail-loud boundary for the column: zero and negative values are refused
at write time by the database, so the resolver never has to guess.

Revision ID: 0280
Revises: 0279
"""

from alembic import op

revision = "0280"
down_revision = "0279"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE agents ADD COLUMN max_pass_input_chars INTEGER "
        "CHECK (max_pass_input_chars IS NULL OR max_pass_input_chars > 0)"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE agents DROP COLUMN max_pass_input_chars")
