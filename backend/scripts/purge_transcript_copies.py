"""Re-run the transcript-copy purge as many times as the copies keep arriving.

    python -m backend.scripts.purge_transcript_copies
    python -m backend.scripts.purge_transcript_copies --dry-run

Fusion's capture re-sends the whole transcript every tick, so `history_events`
accumulates several copies of every event until the engine side stops (RUFU-1361).
The DELETE itself is migration `purge_replayed_transcript_copies` (STAS-545), and
alembic stamps a revision once and skips it forever — so a database that keeps
accumulating copies has no repair unless a door re-runs the same pass.

This script is that door, and the door delegates: it resolves the migration
module by slug and calls its own `purge_copies()` / `survivor_mismatch()`. It
never restates the DELETE. A second copy of the statement in a script is a
second codepath over the same rows, and the two would drift the first time a
bucket rule changes.

Who may run it: an operator, against the database that holds the copies. The
pass commits per bucket (AUTOCOMMIT), so it is interruptible and resumable; a
plain transaction over that table is not viable.

`VACUUM` and `REINDEX` are deliberately NOT run here. VACUUM was tried on the
founder container and died with `could not resize shared memory segment ... No
space left on device`, because its parallel workers ask the 64 MB `/dev/shm`
Docker gives that container for dynamic shared memory. The door runs `ANALYZE`
(cheap, and the planner must learn most of the table's rows are gone) and
prints the two follow-ups as the operator's decisions, exactly as the migration
names them. `pg_total_relation_size` shrinks from neither `ANALYZE` nor a
routine `VACUUM`; file shrink is `REINDEX` or `pg_repack`.

While RUFU-1361 is unlanded the copies keep arriving, which is why the door
exists at all; until the migration is in the graph this script refuses and
names STAS-545 rather than quietly doing nothing.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import sys
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from backend.config import settings

# The identity of the purge definition is the slug, never the number: a
# renumber moves the slug's neighbour, not this string. backend/tests/
# migration_ids.py exists precisely because a test or tool that names an id
# breaks on a renumber.
PURGE_SLUG = "purge_replayed_transcript_copies"
MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
MODULE_ROOT = "backend.migrations.versions"

# Printed as the operator's decisions, never executed here.
VACUUM_FOLLOWUP = "VACUUM (PARALLEL 0, ANALYZE) history_events"
REINDEX_FOLLOWUP = "REINDEX"
_SHM_REASON = (
    "VACUUM's parallel workers ask the 64 MB /dev/shm the founder container "
    "gives Docker for dynamic shared memory; the measured attempt died with "
    "'could not resize shared memory segment ... No space left on device'"
)


def resolve_purge_module(slug: str = PURGE_SLUG):
    """The one migration module whose filename ends in `slug`, imported.

    The walk goes through alembic's own `ScriptDirectory` — the same
    construction `backend/tests/migration_ids.py` uses — so it sees the graph
    the boot-time upgrade sees, not a filename glob. Zero matches raises
    naming both the slug and STAS-545: an unlanded purge definition must be
    visible, never a silent no-op. More than one raises naming both ids: a
    slug collision means the slug no longer identifies one migration.
    """
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    script = ScriptDirectory.from_config(config)
    matches = [
        revision
        for revision in script.walk_revisions()
        if Path(revision.path).stem.split("_", 1)[1] == slug
    ]
    if not matches:
        raise LookupError(
            f"no migration in the alembic graph carries the slug {slug!r}: the purge "
            f"definition is migration {PURGE_SLUG} (STAS-545), and until it lands this "
            f"door has nothing to delegate to. It refuses rather than running a second "
            f"copy of the DELETE from here."
        )
    if len(matches) > 1:
        ids = ", ".join(sorted(revision.revision for revision in matches))
        raise LookupError(
            f"two migrations share the slug {slug!r} (ids {ids}), so the slug does not "
            f"identify one purge definition. Rename one of the two files."
        )
    return importlib.import_module(f"{MODULE_ROOT}.{Path(matches[0].path).stem}")


def _count_rows(conn) -> int:
    return conn.execute(text("SELECT count(*) FROM history_events")).scalar_one()


def _relation_size(conn) -> int:
    return conn.execute(text("SELECT pg_total_relation_size('history_events')")).scalar_one()


def purge_pass(conn, *, buckets=None, purge_module=None) -> dict:
    """The whole delegation contract: two `count(*)` reads, the module's purge,
    the module's mismatch check, and one `ANALYZE`. No SQL of the door's own
    beyond that, and no DELETE in any spelling.

    `buckets` defaults to the module's own `BUCKETS`; passing the module lets a
    test drive the door whether or not the migration has landed. Raises when
    the post-purge `survivor_mismatch` is non-zero, naming the residual count:
    the invariant is the pass's proof, not a hope.
    """
    module = purge_module if purge_module is not None else resolve_purge_module()
    if buckets is None:
        buckets = module.BUCKETS
    rows_before = _count_rows(conn)
    module.purge_copies(conn, buckets)
    rows_after = _count_rows(conn)
    mismatch = module.survivor_mismatch(conn)
    if mismatch:
        raise RuntimeError(
            f"purge finished but survivor_mismatch is still {mismatch}: the survivor "
            f"set and the canonical set disagree. The fix belongs in the purge "
            f"definition, not in a compensating branch here."
        )
    conn.execute(text("ANALYZE history_events"))
    return {
        "rows_before": rows_before,
        "rows_after": rows_after,
        "deleted": rows_before - rows_after,
        "survivor_mismatch": mismatch,
    }


def inspect_pass(conn, *, purge_module=None) -> dict:
    """What `--dry-run` reports: the row count and the mismatch, deleting nothing."""
    module = purge_module if purge_module is not None else resolve_purge_module()
    return {
        "rows": _count_rows(conn),
        "survivor_mismatch": module.survivor_mismatch(conn),
    }


def _asyncpg_url(url: str) -> str:
    if url.startswith("postgresql+asyncpg://"):
        return url
    if url.startswith("postgresql://"):
        return "postgresql+asyncpg://" + url[len("postgresql://") :]
    raise ValueError(
        f"DATABASE_URL {url!r} is neither a postgresql:// nor a postgresql+asyncpg:// "
        f"URL; the door drives it through SQLAlchemy's asyncpg dialect"
    )


async def run(args) -> dict:
    module = resolve_purge_module()
    engine = create_async_engine(_asyncpg_url(settings.DATABASE_URL))
    try:
        async with engine.connect() as connection:

            def _whole_pass(sync_conn):
                # AUTOCOMMIT so each bucket commits on its own: that is what
                # makes the pass interruptible and resumable. A plain
                # transaction would hold millions of deleted-row versions for
                # the whole pass.
                sync_conn = sync_conn.execution_options(isolation_level="AUTOCOMMIT")
                size_before = _relation_size(sync_conn)
                if args.dry_run:
                    result = inspect_pass(sync_conn, purge_module=module)
                    result["size_before"] = size_before
                    return result
                result = purge_pass(sync_conn, buckets=args.buckets, purge_module=module)
                result["size_before"] = size_before
                result["size_after"] = _relation_size(sync_conn)
                return result

            return await connection.run_sync(_whole_pass)
    finally:
        await engine.dispose()


def _print_report(result: dict, *, dry_run: bool) -> None:
    if dry_run:
        print(f"rows {result['rows']}", flush=True)
        print(f"survivor_mismatch {result['survivor_mismatch']}", flush=True)
        print("dry-run: nothing deleted", flush=True)
        return
    print(f"rows_before {result['rows_before']}", flush=True)
    print(f"rows_after {result['rows_after']}", flush=True)
    print(f"rows_deleted {result['deleted']}", flush=True)
    print(f"survivor_mismatch {result['survivor_mismatch']}", flush=True)
    print(f"relation_size_before {result['size_before']}", flush=True)
    print(f"relation_size_after {result['size_after']}", flush=True)
    print(
        f"operator decision (not run here): {VACUUM_FOLLOWUP} — {_SHM_REASON}",
        flush=True,
    )
    print(f"operator decision (not run here): {REINDEX_FOLLOWUP}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--buckets",
        type=int,
        default=None,
        help="bucket count for the purge; default is the migration module's own BUCKETS",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the row count and the survivor mismatch; delete nothing",
    )
    args = parser.parse_args()
    try:
        result = asyncio.run(run(args))
    except (LookupError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr, flush=True)
        raise SystemExit(1)
    _print_report(result, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
