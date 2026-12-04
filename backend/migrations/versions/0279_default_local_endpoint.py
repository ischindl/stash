"""Let an account name one local endpoint as the box that answers for it.

One nullable column, and NULL is the whole point: it means "this account marked nothing",
and every lane keeps the resolution it has today. The flag is a POINTER rather than a
boolean beside a derived pick because the derived pick is the two-values-that-can-disagree
shape STAS-201 objected to: a boolean plus "the oldest box" answers twice, and the two
answers can drift apart the moment a second box is connected.

The reference deliberately has NO `ON DELETE SET NULL`. Silently nulling the pointer is the
quiet switch back to the cloud this card exists to forbid, so the database refuses to delete
a box a live account points at, and `agent_auth.delete_endpoint` refuses first with
`DefaultEndpointInUse` so the route can answer with a reason instead of a constraint name.

No default, no backfill, no `UPDATE`: the migration writes no rows, so every existing
account reads NULL and sees byte-preserved behaviour.

Revision ID: 0279
Revises: 0278
"""

from alembic import op

revision = "0279"
down_revision = "0278"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS default_local_credential_id uuid "
        "REFERENCES user_agent_credentials (id)"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS default_local_credential_id")
