"""Discard the one curator pass sample whose units cannot price a character.

STAS-572's provenance read, row by row. `curator_pass_samples` id 1273 (key
`local:internal`, 34 characters, 220.148046 seconds, observed 2026-12-29 22:19:11Z) is
the maximum of its `SAMPLE_WINDOW`, and `curator_calibration.price` answers the maximum
— so this one row is the price every `local:internal` lane reads, and at 6.47494 s per
character no wall the worker can offer buys even the loader's smallest batch.

The row's provenance is durable and exact, and it is what makes the row invalid rather
than merely dear. Run account 31915 of agent 152840e4 (Wiki curator - Fusion - RunFusion,
a single-phase personal lane of the same account) committed a window that carried one
34-character `session_end` lifecycle event; the reading phase's span — 220.148046 s,
measured from the session's own events with the run's close excluded — is 34 `bash` tool
calls of Stash VFS exploration (`stash search`, `stash ls`, `stash files read-page`).
The numerator is tool-loop latency over content the feed-character denominator never
counted, so the filed 6.47494 s per character is not a price of a character: the same
key's other window rows measure 0.0088-0.0368 s per character over 7 719-8 192
characters on the same box.

Only this row is removed, by its exact immutable id together with the content the
provenance read measured (`calibration_key`, `characters`, `seconds`). The content
predicates matter because bigserial ids are per-database: on a database where id 1273
carries a different row the delete is a no-op instead of silently removing an honest
row, and a row whose content does not match the provenance is left alone instead of
looking purged while the poisoned price stays live. The other sub-floor rows the table
holds (ids 111, 134, 203, 463, 489, 527, 1009, at 0.024-0.30 s per character) are not
proven invalid — a rate above the honest band is not by itself a defect — and no broad
threshold such as `seconds_per_character > 1` may stand in for the evidence. What is
discarded is derived telemetry, not user data: the pass behind the row stands in
`agents`, `agent_run_accounts` and `history_events` regardless. With row 1273 gone the
window's maximum is row 1266 at 0.0368 s per character and the 1410 s wall again buys
the 8 192-character clamp; a window that did become empty would answer the declared
`SEED_SECONDS_PER_CHARACTER`, never a fabricated zero.

Revision ID: 0283
Revises: 0282
"""

from alembic import op

revision = "0283"
down_revision = "0282"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The exact immutable id and measured content the STAS-572 provenance read
    # established; no threshold. The content predicates keep the delete a no-op on
    # any database where id 1273 carries a different row.
    op.execute(
        "DELETE FROM curator_pass_samples "
        "WHERE id = 1273 "
        "AND calibration_key = 'local:internal' "
        "AND characters = 34 "
        "AND seconds = 220.148046"
    )


def downgrade() -> None:
    # No-op, and it cannot be otherwise: the deleted row was the only copy of what that
    # pass measured, and this migration carries no backup of it. Restoring the window
    # would mean re-running the pass, which is not something a downgrade can do.
    pass
