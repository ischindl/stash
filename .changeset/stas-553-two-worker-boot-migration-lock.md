---
"stash": patch
---

A first `docker compose up` of the shipped images no longer sits forever at the
customer-search index migration.

**What was broken, and for whom:** every self-hoster deploying from
`docker-compose.prod.yml` (whose `backend:` lane sets no `command:`, so the image
CMD `uvicorn backend.main:app --workers 2` applies) hit this on its first boot
against an empty database. Both uvicorn workers run `init_db()` at boot, which
serializes migrations with a session-level advisory lock. The lock was acquired
with a blocking `SELECT pg_advisory_lock(715551)`: the second worker parked in
that statement while the first was mid-revision `customer_wiki_search_index`,
and that revision builds its index with `CREATE INDEX CONCURRENTLY` — which
refuses to finish while any transaction older than its snapshot stays open. The
waiting worker's in-flight statement IS such a transaction, so the boot
deadlocked: the migrator waited for the waiter's transaction, the waiter waited
for the migrator's lock, and with no `lock_timeout` set neither side ever gave
up. Measured `pg_stat_activity`: an idle session holding the lock, a session
blocked behind it on the lock statement, a `CREATE INDEX CONCURRENTLY` blocked
behind that. The founder-stack proof never saw it because it boots against a
copy already near head, where only non-concurrent revisions run.

**What the fix is:** `backend/database.py` now acquires the migration lock with
`pg_try_advisory_lock` polled on a one-second interval (`_acquire_migration_lock`),
so between polls the waiting session holds no transaction and the concurrent
index build can finish. A wait that outlasts `MIGRATION_LOCK_WAIT_LIMIT_SECONDS`
— 4x the measured full-chain wall on an empty database, rounded up — raises
`TimeoutError` naming the diagnostic `pg_stat_activity` query instead of hanging
forever. A new test, `backend/tests/test_boot_two_workers_migration.py`, boots
two `init_db()` processes against a scratch empty database and asserts head is
reached with the concurrent index valid, plus a millisecond source-shape guard
that refuses the blocking lock form.

**What did not change:** the shipped boot topology. `--workers 2` stays,
`init_db` stays the migrator, no new container, no compose lane, no
`render.yaml` change, and revision `0256` is byte-identical — its `CONCURRENTLY`
build is deliberate (it must not block page writes) and the defect was who else
was standing in its way.

**The ruling, and why:** of the three candidate directions, the non-blocking
acquisition was picked because it is the necessary core of all three — the cycle
needs one session to sit in an in-flight statement while holding a transaction id
open, and only a non-blocking acquisition removes that. A separate migration
step/container does not break the cycle by itself (the losing replica would still
park in a blocking lock statement), contradicts the shipped deploy model
("migrations run automatically at backend boot"), and would need an operator
Render dashboard change this tree cannot make. Waiting on the resulting stamp
instead of the lock buys nothing over the polled lock — the loser that eventually
takes the lock already finds head reached and applies nothing through alembic's
own one codepath — and adds a second definition of "migration finished" in the
one place where a wrong answer serves traffic against an unmigrated schema.
`CHANGELOG.md`'s Unreleased bullet is the authoritative release note.