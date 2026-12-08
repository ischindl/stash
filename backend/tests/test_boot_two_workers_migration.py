"""Two boot-time processes against an EMPTY database must still reach alembic head.

`backend/Dockerfile` ships `uvicorn backend.main:app --workers 2`, and every
worker runs `init_db()` at boot, which serializes migrations with a session-level
advisory lock. Pre-fix that lock was acquired with a blocking
`SELECT pg_advisory_lock(715551)`: the second worker parks in that statement
while the first is mid-revision `customer_wiki_search_index`, and that revision
builds its index with `CREATE INDEX CONCURRENTLY` — which refuses to finish
while any transaction older than its snapshot stays open. The waiting worker's
in-flight statement IS such a transaction, so the boot deadlocks: the migrator
waits for the waiter's transaction, the waiter waits for the migrator's lock,
and with no lock_timeout set neither side ever gives up.

Two child processes each calling `init_db()` ARE the two `--workers 2` workers
at boot: `backend/main.py` lifespan runs `init_db()` before serving, and the
uvicorn supervisor contributes nothing to the cycle. What this module
deliberately does NOT do: boot uvicorn itself — a real port, demo seeding, the
share-MCP task group and two more imports of the whole app are the price, and
none of them is in the causal chain.

Pre-fix this module's boot test fails on the deadline, not on an assert: the
failure message prints a live `pg_stat_activity` census so the causal chain
(an idle advisory-lock holder, a session blocked behind it on the lock
statement, a `CREATE INDEX CONCURRENTLY` blocked behind that) is read by the
test instead of by hand.

Every other migration test in this suite drives one connection, so none of
them can see two boot-time processes colliding. The scratch-database helpers
here are a fourth copy of the pattern in `test_migration_founder_lineage_reapply.py`;
copying it is deliberate — refactoring the three existing copies into a shared
helper is out of this card's scope. The head is resolved from alembic's own
`ScriptDirectory`, never typed as a revision number.
"""

import asyncio
import os
import re
import sys
import uuid
from pathlib import Path

import asyncpg
from alembic.config import Config
from alembic.script import ScriptDirectory
from cryptography.fernet import Fernet

from backend import database
from backend.tests.migration_ids import MIGRATIONS

_BASE_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql://stash:stash@localhost:5432/stash_test",
)
_ADMIN_URL = _BASE_URL.rsplit("/", 1)[0] + "/postgres"

_REPO_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")

_BOOT_CHILD = "import asyncio; from backend.database import init_db; asyncio.run(init_db())"

# Pre-fix, `backend.database` carries no wait-limit constant and the deadlock
# is unbounded; this generous local bound exists only so the red baseline can
# fail on a deadline instead of hanging forever. Post-fix the product constant
# bounds the wait, so the wall the code promises and the wall the test allows
# cannot drift apart.
_PRE_FIX_BOUND_SECONDS = 600


def _db_url(database_name: str) -> str:
    return _BASE_URL.rsplit("/", 1)[0] + "/" + database_name


def _head_revision() -> str:
    """The head alembic itself would upgrade to — resolved, never typed."""
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    return ScriptDirectory.from_config(config).get_current_head()


async def _create_db(database_name: str) -> None:
    # Guard against a mis-set TEST_DATABASE_URL: without this, a wrong admin
    # URL turns this test into the thing that drops somebody's session database.
    assert _ADMIN_URL.rsplit("/", 1)[-1] == "postgres", (
        f"admin URL must point at the 'postgres' database, got {_ADMIN_URL!r}"
    )
    conn = await asyncpg.connect(_ADMIN_URL)
    await conn.execute(f'DROP DATABASE IF EXISTS "{database_name}"')
    await conn.execute(f'CREATE DATABASE "{database_name}"')
    await conn.close()
    conn = await asyncpg.connect(_db_url(database_name))
    await conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
    await conn.close()


async def _drop_db(database_name: str) -> None:
    conn = await asyncpg.connect(_ADMIN_URL)
    await conn.execute(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        "WHERE datname = $1 AND pid <> pg_backend_pid()",
        database_name,
    )
    await conn.execute(f'DROP DATABASE IF EXISTS "{database_name}"')
    await conn.close()


async def _census(database_name: str) -> str:
    """The live pg_stat_activity of the scratch database, for a timeout report."""
    conn = await asyncpg.connect(_db_url(database_name))
    try:
        rows = await conn.fetch(
            "SELECT pid, state, wait_event_type, wait_event, "
            "pg_blocking_pids(pid) AS blocked_by, left(query, 120) AS query "
            "FROM pg_stat_activity WHERE datname = current_database() ORDER BY pid"
        )
    finally:
        await conn.close()
    return "\n".join(
        f"pid={r['pid']} state={r['state']} wait={r['wait_event_type']}/{r['wait_event']} "
        f"blocked_by={list(r['blocked_by'])} query={r['query']!r}"
        for r in rows
    )


async def test_two_boot_workers_reach_head_on_an_empty_database():
    database_name = "stas553_boot_" + uuid.uuid4().hex[:12]
    child_env = os.environ.copy()
    child_env["DATABASE_URL"] = _db_url(database_name)
    child_env["AUTH0_ENABLED"] = "false"
    # A real container boot carries a minted integrations key; no migration
    # module reads it, but the child env should match what the image ships.
    child_env["INTEGRATIONS_ENCRYPTION_KEY"] = Fernet.generate_key().decode()

    await _create_db(database_name)
    children = []
    try:
        # Spawn both before awaiting either, so the loser parks in its lock
        # wait while the winner is still at the base revision.
        for _ in range(2):
            children.append(
                await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-c",
                    _BOOT_CHILD,
                    cwd=_REPO_ROOT,
                    env=child_env,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
            )

        timeout = getattr(database, "MIGRATION_LOCK_WAIT_LIMIT_SECONDS", _PRE_FIX_BOUND_SECONDS)
        try:
            results = await asyncio.wait_for(
                asyncio.gather(*(child.wait() for child in children), return_exceptions=True),
                timeout=timeout,
            )
        except TimeoutError:
            # Census FIRST, while the cycle is still standing: the whole point
            # of the message is to show an idle lock holder, a session blocked
            # on the lock statement behind it, and a CREATE INDEX CONCURRENTLY
            # blocked behind that.
            census = await _census(database_name)
            for child in children:
                if child.returncode is None:
                    child.kill()
            raise AssertionError(
                f"two boot workers did not reach head within {timeout}s. "
                f"Live census of {database_name}:\n{census}"
            )

        outputs = []
        for child in children:
            stdout, _ = await child.communicate()
            outputs.append(stdout.decode(errors="replace"))
        for child, result in zip(children, results, strict=True):
            assert not isinstance(result, BaseException), f"boot child raised: {result!r}"
            assert child.returncode == 0, (
                f"boot child exited {child.returncode}:\n{outputs[children.index(child)]}"
            )

        # Head reached, exactly one stamp, resolved from alembic — no revision
        # number appears anywhere in this file.
        conn = await asyncpg.connect(_db_url(database_name))
        try:
            stamps = [
                r["version_num"]
                for r in await conn.fetch("SELECT version_num FROM alembic_version")
            ]
            validity = await conn.fetchval(
                "SELECT i.indisvalid FROM pg_index i "
                "WHERE i.indexrelid = to_regclass('idx_pages_customer_search')"
            )
        finally:
            await conn.close()

        assert stamps == [_head_revision()], (
            f"alembic_version must hold exactly the head, got {stamps!r}; child outputs:\n{outputs}"
        )
        # `customer_wiki_search_index` is the one revision in the whole chain
        # that builds with CREATE INDEX CONCURRENTLY, so it is the one index
        # whose successful build proves the concurrent path completed.
        assert validity is True, (
            f"idx_pages_customer_search must be valid after the boot, got {validity!r}"
        )
    finally:
        for child in children:
            if child.returncode is None:
                child.kill()
        await _drop_db(database_name)


def test_the_migration_lock_is_never_acquired_inside_a_statement():
    """Source-shape belt for the boot test above, costing milliseconds.

    Invariant: no session may wait for the migration lock inside an in-flight
    statement, because that statement's transaction is what a concurrent index
    build (revision `customer_wiki_search_index`) waits for. The negative
    lookbehind is what makes `pg_try_advisory_lock` legal and the blocking
    `pg_advisory_lock` form red.
    """
    src = Path(database.__file__).read_text()
    assert "pg_try_advisory_lock" in src
    assert re.search(r"(?<!try_)pg_advisory_lock\(", src) is None
