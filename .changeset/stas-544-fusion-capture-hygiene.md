---
"stash": patch
---

# STAS-544 — a re-runnable door over the transcript-copy purge, and a pass that releases the pseudo project end users

Fusion's capture re-sends the whole transcript every tick, so the event history holds several
copies of every event until the engine side stops (RUFU-1361), and the same pusher bound its
project key (`fusion-proj_<hash>`) as an External Multiplayer end user. This card ships the two
operator passes that repair those facts; no database is cleaned by this change, and the passes
are tools an operator runs.

`python -m backend.scripts.purge_transcript_copies` re-runs the copy purge as often as the
copies keep arriving. Alembic stamps a revision once and skips it forever, so a database that
accumulates copies again had no repair; the door resolves the purge migration
(`purge_replayed_transcript_copies`, STAS-545) by slug — never by revision number — and calls
the migration's own `purge_copies()`/`survivor_mismatch()`. The DELETE exists once: the door
issues no SQL of its own beyond two `count(*)` reads and one `ANALYZE`, and a non-zero
survivor mismatch exits non-zero naming the residual count. While the migration is not in the
graph the door refuses and names STAS-545 rather than quietly doing nothing. It commits per
bucket, so a run is interruptible and resumable, and `VACUUM`/`REINDEX` are printed as the
operator's decision, never run: VACUUM's parallel workers died on the founder container's
64 MB `/dev/shm` in the measured attempt.

`python -m backend.scripts.unbind_pseudo_project_end_users` releases the pseudo end users:
plan by default, writes under `--apply` in one transaction. The sessions bound to those rows
come back with `end_user_id = NULL` and the rows carry `share_wiki = FALSE`, so a project stops
impersonating a customer on the shared-wiki privacy boundary. It selects by prefix comparison
(never `LIKE`, where `_` is a wildcard), refuses the whole run while any targeted row still
carries a `files` or `user_sources` binding — that would leave a half-released identity whose
private curator scope still opens — and deletes nothing: no row, no folder, no page, because
`pages.end_user_id` is `ON DELETE CASCADE`. A second run writes zero rows.

One measured deviation from the card's plan: the plan also asked to clear `wiki_folder_id` to
NULL. The column is `NOT NULL` with a foreign key to `folders` since 0189 and no pending
migration relaxes it (STAS-545's `0280` withdraws the flag and nothing else), measured on both
the founder database and a fresh migration chain. Nulling it would be a schema change, which
this card ships none of. The pointer stays and is inert after release: the released row's
private curator scope never opens, because the `session:` keys are gone with the bindings and a
`file:` or `source:` key is exactly what the refusal stops. Fully nulling the pointer is an
operator decision for a later card.