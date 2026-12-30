"""Migration 0283 discards the one curator pass sample whose units cannot price a character.

STAS-572's provenance read named the row exactly: `curator_pass_samples` id 1273
(`local:internal`, 34 characters, 220.148046 seconds) is the maximum of its
`SAMPLE_WINDOW`, and `curator_calibration.price` answers the maximum — so the row is
the price every `local:internal` lane reads. Its numerator is a reading phase of 34
`bash` tool calls of Stash VFS exploration over a window that carried one 34-character
lifecycle event; the filed 6.47494 s per character is tool-loop latency over feed
characters, two hundred times the same key's honest band.

The migration removes that row by its exact immutable id and nothing else. These tests
pin both halves: the identified row is gone and the honest window rows survive
byte-identical, and a key whose window the purge empties answers the declared seed
through the live reader — never a fabricated zero or a fallback rate.
"""

from __future__ import annotations

import importlib
import os

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from backend.tests.migration_ids import module_for_slug

MIGRATION = module_for_slug("purge_mixed_unit_calibration_sample")

# The row the provenance read established, by its exact immutable id.
POISONED_ID = 1273
# Honest rows of the same window: 7 719-8 192 characters at 0.0088-0.0368 s per character.
HONEST_ROWS = [
    (1272, 8192, 230.1736769382842, 0.028097372673130394),
    (1271, 8192, 223.46845599031076, 0.02727886425662973),
    (1266, 8192, 301.23080784315243, 0.03677133884804107),
]


def _run_upgrade(conn) -> None:
    """The migration's real `upgrade()`, on the path `alembic upgrade head` takes."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = importlib.import_module(MIGRATION)
    with Operations.context(MigrationContext.configure(conn)):
        migration.upgrade()


def _seed(conn, rows) -> None:
    for row_id, characters, seconds, rate in rows:
        conn.execute(
            text(
                "INSERT INTO curator_pass_samples "
                "(id, calibration_key, characters, seconds, seconds_per_character) "
                "VALUES (:id, 'local:internal', :characters, :seconds, :rate)"
            ),
            {"id": row_id, "characters": characters, "seconds": seconds, "rate": rate},
        )


def _remaining(conn) -> list[dict]:
    rows = conn.execute(
        text(
            "SELECT id, characters, seconds, seconds_per_character "
            "FROM curator_pass_samples WHERE calibration_key = 'local:internal' ORDER BY id"
        )
    ).mappings()
    return [dict(row) for row in rows]


async def _rolled_back(work) -> None:
    """Run `work(sync_connection)` and put every byte back afterwards."""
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


@pytest.mark.asyncio
async def test_the_identified_row_is_removed_and_the_honest_window_survives():
    """AC: the purge deletes id 1273 by its exact id and nothing else.

    A threshold purge (`seconds_per_character > 1`) would also take the honest rows or
    miss a differently-shaped invalid one; the id delete takes exactly the row the
    evidence names, and the honest window — the rows a later `price` reads as its
    maximum — survives byte-identical.
    """

    def work(conn):
        _seed(conn, [(POISONED_ID, 34, 220.148046, 6.474942529411765)] + HONEST_ROWS)
        _run_upgrade(conn)
        remaining = _remaining(conn)
        assert {row["id"] for row in remaining} == {row[0] for row in HONEST_ROWS}, remaining
        by_id = {row["id"]: row for row in remaining}
        for row_id, characters, seconds, rate in HONEST_ROWS:
            row = by_id[row_id]
            assert row["characters"] == characters
            assert row["seconds"] == seconds
            assert row["seconds_per_character"] == rate

    await _rolled_back(work)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "calibration_key, characters, seconds, rate",
    [
        ("local:internal", 8192, 230.1736769382842, 0.028097372673130394),
        ("another:route", 34, 220.148046, 6.474942529411765),
    ],
    ids=["same-key-different-content", "different-key"],
)
async def test_a_row_at_the_purged_id_with_different_content_survives(
    calibration_key, characters, seconds, rate
):
    """AC: the delete is guarded by the measured content, not the bare id.

    bigserial ids are per-database: where id 1273 carries a row that does not match
    the measured provenance, the migration must be a no-op — never silently delete an
    honest row, and never leave a mismatched row looking purged while the poisoned
    price stays live.
    """

    def work(conn):
        conn.execute(
            text(
                "INSERT INTO curator_pass_samples "
                "(id, calibration_key, characters, seconds, seconds_per_character) "
                "VALUES (:id, :key, :characters, :seconds, :rate)"
            ),
            {
                "id": POISONED_ID,
                "key": calibration_key,
                "characters": characters,
                "seconds": seconds,
                "rate": rate,
            },
        )
        _run_upgrade(conn)
        rows = [
            dict(row)
            for row in conn.execute(
                text("SELECT id, calibration_key, characters, seconds FROM curator_pass_samples")
            ).mappings()
        ]
        assert len(rows) == 1, rows
        row = rows[0]
        assert row["id"] == POISONED_ID
        assert row["calibration_key"] == calibration_key
        assert row["characters"] == characters
        assert row["seconds"] == seconds

    await _rolled_back(work)


@pytest.mark.asyncio
async def test_a_window_the_purge_empties_answers_the_declared_seed(pool):
    """The migration's own empty-window case, proved against the live reader.

    The founder window keeps eleven honest rows once id 1273 is gone, so the empty
    window is this test's case rather than the deployment's: with the only sample being
    the purged row, `price` must answer the declared seed — never a fabricated zero or
    a fallback rate. The upgrade runs committed here (the suite's autouse cleanup
    truncates every table after the test) because `price` reads through its own pool
    and cannot see a rolled-back delete.
    """
    from backend.services import curator_calibration

    engine = create_async_engine(
        os.environ["TEST_DATABASE_URL"].replace("postgresql://", "postgresql+asyncpg://", 1)
    )
    try:
        async with engine.connect() as conn:
            await conn.execute(
                text(
                    "INSERT INTO curator_pass_samples "
                    "(id, calibration_key, characters, seconds, seconds_per_character) "
                    "VALUES (1273, 'local:internal', 34, 220.148046, 6.474942529411765)"
                )
            )
            await conn.run_sync(_run_upgrade)
            await conn.commit()
    finally:
        await engine.dispose()

    assert (
        await pool.fetchval(
            "SELECT count(*) FROM curator_pass_samples WHERE calibration_key = 'local:internal'"
        )
        == 0
    )
    rate, source = await curator_calibration.price("local:internal")
    assert source == "seed", "an emptied window must not answer a measured rate"
    assert rate == curator_calibration.seed_for("local:internal")
