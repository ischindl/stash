"""Smoke test: Alembic can run upgrade head on a clean database, and the one data
migration this card ships does the data correction it claims to do."""

import importlib
import os
import subprocess
import sys

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from backend.services import curator_calibration

from .migration_ids import module_for_slug


def test_alembic_upgrade_head():
    """alembic upgrade head completes without error on the test database."""
    db_url = os.environ.get(
        "TEST_DATABASE_URL",
        "postgresql://stash:stash@localhost:5432/stash_test",
    )
    # Temporarily set DATABASE_URL for the subprocess
    env = os.environ.copy()
    env["DATABASE_URL"] = db_url

    repo_root = os.path.join(os.path.dirname(__file__), "..", "..")
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"alembic upgrade head failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )


def test_alembic_history_is_linear():
    """alembic history must not contain branches or merge points."""
    repo_root = os.path.join(os.path.dirname(__file__), "..", "..")
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "history", "--verbose"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    # No branch or merge markers in a linear chain
    assert "Branch" not in result.stdout
    assert "Merge" not in result.stdout


@pytest.mark.asyncio
async def test_the_mixed_unit_purge_empties_the_window_and_the_price_returns_to_its_seed(pool):
    """Every pre-fix sample is discarded, and the lane re-prices itself from its next pass.

    The window cannot be curated because the table cannot say which row it would be curating:
    `curator_pass_samples` carries arithmetic only - no session, no lane, no run stamp - so a
    row that filed a committed pass's WHOLE wall is byte-identical to one that filed only the
    read phase the grant pays for. And `price` answers the MAXIMUM of the newest twelve, so a
    single surviving mixed row holds the lane dear until twelve honest passes age it out. The
    only lawful repair is the whole window.

    The seed is the documented answer for an empty window, and for `local:internal` it is
    dearer (0,12) than every honest founder reading (0,0585-0,1107), so the direction of the
    one-pass cost is a smaller grant, never a runaway one. One honest row then re-teaches the
    lane, which is what makes the purge a reset rather than a reset-to-broken.
    """
    key = "local:internal"
    founder_window = [
        # The two mixed-unit rows the intake names: both filed `seconds = 930.0`, one at
        # 0,1958 and one at 0,3195 seconds per character.
        (4_750, 930.0),
        (2_911, 930.0),
        # Three honest digest-phase readings from the same window, 2026-11-23: the
        # 0,0585 / 0,0933 / 0,1107 band the intake measures as the lane's true cost.
        (4_651, 272.1),
        (3_506, 327.1),
        (2_889, 319.8),
    ]
    for characters, seconds in founder_window:
        await curator_calibration.observe(key, characters, seconds)

    poisoned, source = await curator_calibration.price(key)
    assert source == "measured"
    assert poisoned == pytest.approx(930 / 2_911), "the dearest mixed row IS the lane's price"
    assert round(poisoned, 4) == 0.3195

    migration = importlib.import_module(module_for_slug("personal_calibration_mixed_unit_purge"))
    engine = create_async_engine(
        os.environ["TEST_DATABASE_URL"].replace("postgresql://", "postgresql+asyncpg://", 1)
    )

    def migrate(conn):
        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()

    try:
        async with engine.begin() as conn:
            await conn.run_sync(migrate)
    finally:
        await engine.dispose()

    assert await pool.fetchval("SELECT count(*) FROM curator_pass_samples") == 0
    assert await curator_calibration.price(key) == (curator_calibration.seed_for(key), "seed")

    # The window is empty, not closed: the next honest pass teaches the lane outright.
    await curator_calibration.observe(key, 3_506, 327.1)
    retaught, source = await curator_calibration.price(key)
    assert source == "measured"
    assert retaught == pytest.approx(327.1 / 3_506)
