"""The pointer column, on an account that already exists (migration `default_local_endpoint`).

Two facts matter about this schema change and neither is visible to a schema-only check
of a freshly created database:

    - an account that marked nothing must read NULL after the upgrade, because NULL is
      the state in which every lane keeps today's resolution. A default of, say, the
      oldest box would silently opt every existing account in;
    - deleting the box a live account points at must FAIL at the database, not null the
      pointer. `ON DELETE SET NULL` would be the quiet switch back to the cloud this
      pointer exists to prevent, and a route-level check can be bypassed by any path that
      skips it (ruling 9). So this asserts the constraint, not just the refusal in
      `agent_auth.delete_endpoint`.

Shaped after `test_migration_local_endpoint_thinking.py`: seed at the migration's own
parent revision, walk the chain, assert. The parent is looked up from the graph by slug,
never remembered, so a renumber cannot move the seed point in silence.
"""

import json
import os
import subprocess
import sys
import uuid

import asyncpg
import pytest
from cryptography.fernet import Fernet

from backend.tests.migration_ids import down_revision_of_slug

_BASE_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql://stash:stash@localhost:5432/stash_test",
)
_ADMIN_URL = _BASE_URL.rsplit("/", 1)[0] + "/postgres"
_MIG_DB = "stash_mig_default_box_" + uuid.uuid4().hex[:12]
_MIG_URL = _BASE_URL.rsplit("/", 1)[0] + "/" + _MIG_DB

_PREVIOUS_REVISION = down_revision_of_slug("default_local_endpoint")

# The seeded box's secret must be a real encrypted doc: every migration at or after
# `local_endpoint_thinking_format` (0281) decrypts each local row to stamp the sixth
# doc key, so garbage bytes here would fail the upgrade this test walks to head.
_KEY = Fernet.generate_key().decode()
_BOX = Fernet(_KEY.encode())
# The doc shape a row carried before 0281: five keys, no thinking_format. 0281 stamps
# `none` onto it; this test asserts nothing about the doc, only the pointer column.
_BOX_DOC = {
    "base_url": "http://box.lan:8000/v1",
    "model": "qwen2.5:7b",
    "context_window": 32768,
    "api_key": None,
    "thinking": "off",
}


def _alembic(target: str) -> None:
    env = os.environ.copy()
    env["DATABASE_URL"] = _MIG_URL
    env["INTEGRATIONS_ENCRYPTION_KEY"] = _KEY
    repo_root = os.path.join(os.path.dirname(__file__), "..", "..")
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", target],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"alembic upgrade {target} failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )


async def _create_db() -> None:
    conn = await asyncpg.connect(_ADMIN_URL)
    await conn.execute(f'DROP DATABASE IF EXISTS "{_MIG_DB}"')
    await conn.execute(f'CREATE DATABASE "{_MIG_DB}"')
    await conn.close()
    conn = await asyncpg.connect(_MIG_URL)
    await conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
    await conn.close()


async def _drop_db() -> None:
    conn = await asyncpg.connect(_ADMIN_URL)
    await conn.execute(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        "WHERE datname = $1 AND pid <> pg_backend_pid()",
        _MIG_DB,
    )
    await conn.execute(f'DROP DATABASE IF EXISTS "{_MIG_DB}"')
    await conn.close()


async def _seed_account() -> tuple[uuid.UUID, uuid.UUID]:
    """One account and one connected box, both written BEFORE the column exists."""
    conn = await asyncpg.connect(_MIG_URL)
    user = await conn.fetchval(
        "INSERT INTO users (name, display_name) VALUES ('box-owner', 'box-owner') RETURNING id"
    )
    box = await conn.fetchval(
        "INSERT INTO user_agent_credentials (user_id, provider, kind, secret_enc, name) "
        "VALUES ($1, 'local', 'endpoint', $2, 'box') RETURNING id",
        user,
        _BOX.encrypt(json.dumps(_BOX_DOC).encode()),
    )
    await conn.close()
    return user, box


@pytest.mark.asyncio
async def test_an_existing_account_reads_no_default_and_its_box_cannot_be_deleted():
    await _run()


async def _run() -> None:
    await _create_db()
    try:
        await _seed_before_upgrade()
        user, box = await _seed_account()
        _alembic("head")

        conn = await asyncpg.connect(_MIG_URL)
        try:
            # Nothing was backfilled: the account that marked nothing has no default,
            # so every lane it takes keeps the resolution it has today.
            assert (
                await conn.fetchval(
                    "SELECT default_local_credential_id FROM users WHERE id = $1", user
                )
                is None
            )

            # Point at the box, then try to delete it by every path the application
            # does not take. The row survives and the pointer survives with it.
            await conn.execute(
                "UPDATE users SET default_local_credential_id = $2 WHERE id = $1", user, box
            )
            with pytest.raises(asyncpg.ForeignKeyViolationError):
                await conn.execute("DELETE FROM user_agent_credentials WHERE id = $1", box)
            assert (
                await conn.fetchval(
                    "SELECT default_local_credential_id FROM users WHERE id = $1", user
                )
                == box
            )
            # What the column guarantees is that the id names SOME credential row; that
            # it names one of THIS account's boxes is the writer's rule
            # (`set_default_local_credential` scopes by user_id), not a constraint this
            # migration can express, so it is not asserted here.
        finally:
            await conn.close()
    finally:
        await _drop_db()


async def _seed_before_upgrade() -> None:
    _alembic(_PREVIOUS_REVISION)
