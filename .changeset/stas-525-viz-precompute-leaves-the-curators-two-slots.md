---
"stash": patch
---

`backend.tasks.viz.precompute` no longer shares a worker pool with the curator
family: it has a queue of its own (`viz`) and a lane of its own (`viz-worker`,
`--concurrency=1`), so a 300 s-cadence cache warm-up is never what makes a curator wait.

**What starved:** the precompute task beats every 300 s, walks up to `BATCH_SIZE = 20`
users serially, and per user fits a 3D UMAP inline through
`analytics_service.get_embedding_projection(..., refresh=True)`. It was routed to
`heavy`, the queue the curator family runs on (`run_scheduled_agent`,
`run_curator_now`, `run_curator_part`), and `heavy` boots with `--concurrency=2`, so a
deployment gives that family exactly two slots and precompute was competing for them.
Beat has no in-flight guard, so a run slower than its own cadence is joined by the next
dispatch while it still holds a slot.

**Measured, on the founder stack, read-only from `docker logs` (2026-11-30 11:13:22 to
2026-12-03 00:48:22, a 61.6 h window):** 739 `viz.precompute ... succeeded` lines, which
is that window divided by 300 s - the cadence fired without missing. Occupancy of the
heavy lane in the same window: `viz.precompute` 739 runs and 6105 s, against the curator
family's 162 runs and 15417 s (`run_scheduled_agent` 16 runs / 7504 s / max 930 s,
`run_curator_part` 140 / 5530 / max 700 s, `run_curator_now` 6 / 2383 / max 495 s). So a
cache warmer held 28% of every busy second on the lane that runs the product. The number
that names the defect: 12 of those 739 runs outlasted the 300 s cadence, the slowest at
585.7 s - twelve windows in which beat's next dispatch joined a run that still held a
slot. Most of the other 727 finish in milliseconds on an empty or fresh batch, which is
why this went unnoticed: the cost is all tail.

**What is NOT proven by those numbers:** that a specific curator run ever sat queued
behind a precompute run. `succeeded` lines cannot show queue-wait, and the 125
overlapping viz/curator intervals this card computed are equally consistent with
`--concurrency=2` running both at once. What is measured is that the two families shared
two slots, that the warm-up's tail exceeded its own cadence twelve times, and that the
lane was busy enough for that to matter. The card's mechanism is arithmetic over tracked
files plus that tail measurement; it is not a per-incident causal claim.

**What the lane is now:** `Queue("viz")` declared, `"backend.tasks.viz.precompute":
{"queue": "viz"}` routed, and a `viz-worker` booted at `--concurrency=1` in both
repo-defined launchers (`start.sh` and `docker-compose.prod.yml`) plus pinned in both
non-published overlays. Concurrency 1 is a decision, not a default: `_UMAP_LOCK` already
serializes UMAP inside one process, the comment above `heavy-worker` budgets "2 children
x 800MB plus the parent inside a 2GB box", so a third worker process earns its RAM only
at one child. Worst case for viz therefore falls from two contended slots to one
dedicated slot, and that is the point - viz is the only cache here whose cold path is an
inline recompute inside one HTTP request rather than a lost curator position, so a late
warm costs latency and a late curator turn costs the product. The cheaper alternative -
adding `viz` to the existing `worker` lane's queue list - was rejected because it would
put a minutes-long CPU-bound batch into the pool that `test_celery_routing.py` exists to
keep snappy; the convention for "can hold a worker slot for minutes" is a pool of its
own, which is why `heavy` and `sync` exist. `sync` is the measured fix for this same
starvation on this same queue in 2026-09.

**What was verified rather than declared:** against a Redis broker this card started
(port 56379), one `precompute.delay()` produced `llen viz` = 1 and `llen heavy` = 0, and
a worker started with `-Q viz` against a scratch database received the task, printed
`db pool opened` from its worker-init hook, and completed it. The routing is measured,
not just written down.

**What the tests now refuse:** `test_no_beat_task_shares_the_curator_lane` asserts no
beat task routes to `heavy`, read off `task_routes` and not only off a hand-maintained
task list, so a future beat task cannot be parked on the curator queue without reddening.
`test_every_declared_queue_is_consumed_by_a_launcher` parses `-Q` out of `start.sh` and
`docker-compose.prod.yml` and requires both to cover the declared set in both directions -
a declared queue nobody boots a consumer for is not broken, it is silent.

**The operator leg no test can hold, stated in full:** a routed queue is real only where
something boots a consumer, and half of that is outside this repo. The hosted Render
worker for joinstash.ai has no blueprint here - `render.yaml` states the repo defines only
`aspose-pptx` and the rest is configured in the Render dashboard - so its worker command
must be READ there, and the outcome is a genuine fork. If that command carries no `-Q`
flag at all, celery consumes exactly the queues in `task_queues` and `viz` arrives for
free at the next deploy; if it carries an explicit `-Q`, then `viz` must be added to that
list or precompute stops running in hosted prod silently, with every local test green.
This card cannot read that command and no test in this repo can. The second leg is the
founder stack: `docs/trunk-publish-and-deploy.md` now names `viz-worker` in the live
`up -d --no-deps` command and in the `docker inspect` list, and that line is a command a
human copies, so the lane is repo-complete at landing and running only after the next pin
is cut over with that command. Routing moves with the image and the consumer moves with
the runbook, which is why both change in this one commit.

**What this does not fix:** the selection query in `_precompute` keeps a user whose
projection write failed permanently eligible and permanently first, because a failure
after the density INSERT leaves `ep.computed_at` NULL, which satisfies its `WHERE` clause
and sorts at epoch in its `ORDER BY LEAST(COALESCE(...), COALESCE(...))`. That user is
re-picked at the head of every beat forever. Lane separation moves that waste somewhere
nobody else needs it; it does not remove it. `BATCH_SIZE`, the 300 s cadence, and any
in-flight dedupe are untouched by design, so `test_celery_visibility_timeout.py` has
nothing new to read.

**On this directory:** `.changeset/` has no tooling consuming it in this repo - no
changeset binary, no version/bump wiring - so these files are release prose for a human
reading `git log`, not an input to the publish step. The published release notes remain
`CHANGELOG.md`, which this card deliberately does not touch.
