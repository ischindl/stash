"""Release the pseudo end users a replaying pusher bound its project key to.

    python -m backend.scripts.unbind_pseudo_project_end_users
    python -m backend.scripts.unbind_pseudo_project_end_users --apply

Fusion's capture sent its project key (`fusion-proj_<hash>`) as the External
Multiplayer `user_id`, so `end_user_service.get_or_create_end_user` minted an
`end_users` row plus a protected wiki folder per project, and `share_wiki`'s
TRUE column default handed each project the shared-wiki gate its developer
never granted. This pass undoes that: the sessions bound to those rows come
back with `end_user_id = NULL`, the rows carry `share_wiki = FALSE`, and a
project stops impersonating a customer on the privacy boundary.

DEVIATION FROM THE PLAN, MEASURED 2026-12-14: the plan also says to clear
`wiki_folder_id` to NULL. The schema forbids it — `end_users.wiki_folder_id`
is `NOT NULL` with a foreign key to `folders` since 0189 and never relaxed
(the psql describe output on the founder database and on a fresh chain both
print `not null`), and no pending migration relaxes it: STAS-545's `0280` withdraws
the flag and nothing else. Nulling the column would be a schema change, which
this card must not make. The pointer therefore stays, and after this pass it
is inert: the curator's private scope for a released row never opens, because
the `session:` keys are gone with the bindings and a `file:` or `source:` key
is exactly what the refusal below stops. Fully nulling the pointer is an
operator decision for a later card, not this one's to force.

Who may run it: an operator. The plan is the default and writes nothing; the
writes happen only under `--apply`, in one transaction.

The refusal is what keeps the curator alive. `scoped_curation_service._pass_scopes`
reads every end-user row and opens a private scope per end user whose
destination is that row's `wiki_folder_id`, appended only when the scope holds
`session:`, `file:` or `source:` keys. Releasing the sessions removes the
`session:` keys, but a `files` or `user_sources` row would still open a scope
for a row this pass has released — a half-released identity. So any targeted
row that still carries a `files` or `user_sources` binding refuses the pass
and names the rows. Re-home those rows first; a guard inside `load_scope`
would be a scope expansion this card does not own.

Deletes nothing. Ever. Not a row, not a folder, not a page: `pages.end_user_id`
is `ON DELETE CASCADE`, so deleting a pseudo row would destroy the curated
pages it owns and strand the folder that holds it. The rows themselves stay;
only the bindings and the gate are released.

The prefix is imported from the purge migration's own constant (the module
`backend/scripts/purge_transcript_copies.py` resolves), never typed a third
time; while that migration is unlanded this script refuses the same way the
door does.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from backend import database
from backend.scripts.purge_transcript_copies import resolve_purge_module


class PseudoBindingRefused(RuntimeError):
    """A targeted row still carries a `files` or `user_sources` binding."""


def pseudo_project_prefix() -> str:
    """The prefix comes from the purge migration's own constant, resolved by
    slug; an unlanded purge definition refuses this script the same way it
    refuses the door."""
    return resolve_purge_module().PSEUDO_PROJECT_PREFIX


async def plan(pool, prefix: str) -> list[dict]:
    """One row per targeted end user: identity, the gate, the folder pointer,
    and the four dependent counts.

    The selection is a prefix comparison, never `LIKE`: `_` is a wildcard in a
    `LIKE` pattern, and the migration carries the same comment.
    """
    rows = await pool.fetch(
        "SELECT e.id, e.external_id, e.workspace_id, e.share_wiki, e.wiki_folder_id, "
        "  (SELECT count(*) FROM sessions s WHERE s.end_user_id = e.id) AS sessions, "
        "  (SELECT count(*) FROM files f WHERE f.end_user_id = e.id) AS files, "
        "  (SELECT count(*) FROM user_sources us WHERE us.end_user_id = e.id) AS sources, "
        "  (SELECT count(*) FROM pages p WHERE p.end_user_id = e.id) AS pages "
        "FROM end_users e "
        "WHERE left(e.external_id, char_length($1)) = $1 "
        "ORDER BY e.external_id",
        prefix,
    )
    return [dict(row) for row in rows]


def refuse_bound(rows: list[dict]) -> None:
    """The refusal that keeps the curator alive: a `files` or `user_sources`
    binding would open a private curator scope for a row this pass is about to
    release — a half-released identity. Refuse and name the rows; never
    release through it."""
    bound = [row for row in rows if row["files"] or row["sources"]]
    if not bound:
        return
    details = ", ".join(
        f"{row['external_id']} (files={row['files']}, sources={row['sources']})" for row in bound
    )
    raise PseudoBindingRefused(
        f"refusing to release: {details} still carry files or user_sources rows. "
        "Releasing a row that still carries those bindings would leave a "
        "half-released identity whose files or sources still open a private "
        "curator scope. Re-home those rows first."
    )


def _print_row(row: dict) -> None:
    print(
        f"{row['external_id']} workspace={row['workspace_id']} "
        f"share_wiki={str(row['share_wiki']).lower()} "
        f"wiki_folder_id={row['wiki_folder_id']} "
        f"sessions={row['sessions']} files={row['files']} "
        f"sources={row['sources']} pages={row['pages']}",
        flush=True,
    )


async def apply(pool, prefix: str) -> dict:
    """Plan, refuse if bound, then release in one transaction. Both statements
    are naturally idempotent: a second run writes zero rows in both."""
    rows = await plan(pool, prefix)
    refuse_bound(rows)
    ids = [row["id"] for row in rows]
    sessions_updated = users_updated = 0
    if ids:
        async with pool.acquire() as conn:
            async with conn.transaction():
                status = await conn.execute(
                    "UPDATE sessions SET end_user_id = NULL WHERE end_user_id = ANY($1::uuid[])",
                    ids,
                )
                sessions_updated = int(status.rsplit(" ", 1)[-1])
                status = await conn.execute(
                    "UPDATE end_users SET share_wiki = FALSE "
                    "WHERE id = ANY($1::uuid[]) AND share_wiki",
                    ids,
                )
                users_updated = int(status.rsplit(" ", 1)[-1])
    return {
        "rows": rows,
        "after": await plan(pool, prefix),
        "sessions_updated": sessions_updated,
        "users_updated": users_updated,
    }


async def run(args) -> int:
    prefix = pseudo_project_prefix()
    await database.init_pool()
    pool = database.get_pool()
    rows = await plan(pool, prefix)
    print(f"targeted={len(rows)}", flush=True)
    for row in rows:
        _print_row(row)
    try:
        refuse_bound(rows)
    except PseudoBindingRefused as exc:
        print(f"error: {exc}", file=sys.stderr, flush=True)
        return 2
    if not args.apply:
        print("plan only; rerun with --apply to write", flush=True)
        return 0
    result = await apply(pool, prefix)
    print(f"sessions_updated {result['sessions_updated']}", flush=True)
    print(f"users_updated {result['users_updated']}", flush=True)
    print("after-state", flush=True)
    for row in result["after"]:
        _print_row(row)
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="write the release; default prints the plan only",
    )
    args = parser.parse_args()
    try:
        code = asyncio.run(run(args))
    except LookupError as exc:
        # The unlanded purge definition: refuse the same way the door does.
        print(f"error: {exc}", file=sys.stderr, flush=True)
        raise SystemExit(1)
    raise SystemExit(code)


if __name__ == "__main__":
    main()
