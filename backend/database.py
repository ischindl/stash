"""Database pool management and schema initialisation via Alembic."""

import asyncio
import functools
import json
import os
import time

import asyncpg
from pgvector.asyncpg import register_vector

from .config import settings

pool: asyncpg.Pool | None = None

MIGRATION_LOCK_KEY = 715551  # arbitrary app-wide key
MIGRATION_LOCK_POLL_SECONDS = 1.0
# Measured 2026-12-07 on ref cfdf8dff3: the full 0001-0279 chain on an empty
# database took 3 s (CHAIN_WALL), so the limit is 4x that rounded UP to the
# next whole 60 s. It is a wedge detector, not a throughput budget: a healthy
# chain must fit inside it with room.
MIGRATION_LOCK_WAIT_LIMIT_SECONDS = 60


async def _acquire_migration_lock(conn: asyncpg.Connection) -> None:
    """Take the cross-process migration lock without ever waiting inside a statement.

    `pg_advisory_lock` blocks, and a blocked statement is an in-flight statement, and an
    in-flight statement holds this session's transaction id open. Revision
    `customer_wiki_search_index` builds its index with `CREATE INDEX CONCURRENTLY`, which
    will not finish while any transaction older than its snapshot stays open. A second
    boot that waits here while the first is mid-that-revision therefore deadlocks the
    whole boot: the migrator waits for this session's transaction, this session waits for
    the migrator's lock, and with no lock_timeout set neither side ever gives up.
    `pg_try_advisory_lock` answers immediately, so between polls this session holds no
    transaction and the index build can finish.
    """
    deadline = time.monotonic() + MIGRATION_LOCK_WAIT_LIMIT_SECONDS
    while not await conn.fetchval("SELECT pg_try_advisory_lock($1)", MIGRATION_LOCK_KEY):
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"the migration lock (key {MIGRATION_LOCK_KEY}) has been held by another "
                f"process for {MIGRATION_LOCK_WAIT_LIMIT_SECONDS}s without alembic reaching "
                "head. Read the holders and waiters with: SELECT pid, state, wait_event_type, "
                "wait_event, pg_blocking_pids(pid) AS blocked_by, left(query, 120) AS query "
                "FROM pg_stat_activity WHERE datname = current_database() ORDER BY pid"
            )
        await asyncio.sleep(MIGRATION_LOCK_POLL_SECONDS)


async def _init_connection(conn: asyncpg.Connection) -> None:
    await register_vector(conn)
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
    await conn.set_type_codec("json", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def init_db() -> None:
    global pool

    # Bootstrap pgvector extension before pool creation so that the codec
    # registration in _init_connection succeeds on every new connection.
    bootstrap = await asyncpg.connect(settings.DATABASE_URL)
    try:
        await bootstrap.execute("CREATE EXTENSION IF NOT EXISTS vector")
    finally:
        await bootstrap.close()

    # Run all pending Alembic migrations.
    # We use a thread-pool executor so that Alembic's sync SQLAlchemy code
    # doesn't block the event loop.
    def _run_alembic():
        # alembic.ini lives next to pyproject.toml at the repo root
        from alembic import command as alembic_cmd
        from alembic.config import Config

        repo_root = os.path.join(os.path.dirname(__file__), "..")
        cfg = Config(os.path.join(repo_root, "alembic.ini"))
        alembic_cmd.upgrade(cfg, "head")

        # Managed env tracks its own revision chain in `alembic_version_managed`
        # — only relevant when Auth0 is wired up. Run it here so deploys don't
        # need a separate migration step (start.sh handles this for local dev).
        if settings.AUTH0_ENABLED:
            managed_ini = os.path.join(repo_root, "backend", "managed", "alembic.ini")
            if os.path.exists(managed_ini):
                managed_cfg = Config(managed_ini)
                alembic_cmd.upgrade(managed_cfg, "head")

    # Serialize migrations across processes: with --workers 2 (and two Render
    # instances) several backends boot concurrently, and alembic has no lock of
    # its own — concurrent `upgrade head` runs race on alembic_version. The
    # session-level advisory lock is held until the connection closes, which is
    # why the connection is dedicated. Acquisition is non-blocking
    # (`pg_try_advisory_lock`, polled): a session waiting inside a statement is
    # an open transaction, and revision `customer_wiki_search_index` builds its
    # index `CONCURRENTLY`, which waits for exactly those transactions to close.
    loop = asyncio.get_running_loop()
    lock_conn = await asyncpg.connect(settings.DATABASE_URL)
    try:
        await _acquire_migration_lock(lock_conn)
        await loop.run_in_executor(None, functools.partial(_run_alembic))
    finally:
        await lock_conn.close()

    pool = await asyncpg.create_pool(
        settings.DATABASE_URL,
        min_size=settings.DB_POOL_MIN,
        max_size=settings.DB_POOL_MAX,
        init=_init_connection,
    )


async def init_pool() -> None:
    """Open the asyncpg pool without running migrations.

    Used by Celery workers — the FastAPI backend process is the only one
    that runs Alembic. Workers should wait for the backend's migrations,
    but the pool itself can be opened independently.
    """
    global pool
    if pool is not None:
        return
    pool = await asyncpg.create_pool(
        settings.DATABASE_URL,
        min_size=settings.DB_POOL_MIN,
        max_size=settings.DB_POOL_MAX,
        init=_init_connection,
    )


async def close_db() -> None:
    global pool
    if pool:
        await pool.close()
        pool = None


def get_pool() -> asyncpg.Pool:
    assert pool is not None, "Database pool not initialised — call init_db() first"
    return pool
