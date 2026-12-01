---
"stash": patch
---

`origin/main` (`aa815f03ad89394caf24af2c69bd90e4b7e61701`) is inside our ancestry on the STAS-526
lane, and it is **not** inside `refs/heads/main` yet. Measured on the lane ref, fetch-free, against
the absorbed SHA rather than a re-fetched ref: `git merge-base --is-ancestor refs/remotes/origin/main
refs/heads/fusion/stas-526` exits **0** and `git rev-list --count b40feb985..refs/remotes/origin/main`
prints **0** upstream commits left over. On the trunk the same predicate is FALSE: `refs/heads/main`
sits at `10e54ed57`, `git rev-list --left-right --count refs/heads/main...refs/remotes/origin/main`
prints **636/6**, and that 6 is the whole debt this card exists to clear. Forwardness for a fast-forward
already holds: `git merge-base --is-ancestor refs/heads/main refs/heads/fusion/stas-526` exits **0**,
`git rev-list --left-right --count refs/heads/main...HEAD` prints **0 8**. The debt is cleared on the
lane and still open on the trunk; the trunk write is an operator leg, named under *Landing*.

**Shape: one two-parent merge, with one ordinary commit on top of it and nothing rewritten underneath
it.** No rebase, no squash, no cherry-pick series.

| commit | parents | what it is |
|---|---|---|
| `b40feb985` | `10e54ed57` (trunk) + `aa815f03a` (upstream) | the absorb; merge base `419efb459` |
| `b6f2222ed` | `b40feb985` | `0.1.494` -> `0.1.495`: pyproject, six GHCR pins, `uv lock` |
| `27ba9e774` | `b6f2222ed` | the two prose claims the ceiling's death orphaned in `docs/` |

Against the naive `git merge-tree` of the same two parents (`250fb8630`) the committed merge tree
(`fdac70a85`) deviates in **19** files, which is the hand-resolved set: the 11 conflicted paths plus
eight files that carry the consequences of a deletion rather than a conflict.

**What users get.** Over `refs/heads/main` the lane moves **19 files (+420 / -581)**. Six upstream
commits enter our ancestry: `21f4f3d16` (#1274, a stale-session error left raw where a client saw it),
`091a86370` (the curator turn wall measured as upstream's own `AGENT_TURN_TIMEOUT_SECONDS + 120`,
which retired our separately-derived wall), `9295b6410` (a document without a kind no longer burns a
run), `1f89990a5` (#1286, a failed curator run leaves no half-written page), `7477b7d63` (#1297,
catch-up passes run until the backlog is gone), `aa815f03a` (release `0.1.494`, plugin `0.1.563`).
Nothing else of theirs was pending: the rest of their 636-file delta was already ours, which is why
the lane moves nineteen files and not six hundred.

**The semantic centre, and which side won what.** `backend/tasks/agent_schedules.py` is where upstream
#1297 and our own STAS-512 drain met, and they are two axes of one loop, not two implementations of one
thing: upstream bounds *how long the curator may keep reading*, our drain bounds *how far behind the
read position may sit*. Cadence lost its number; the read position kept every mechanism it had,
untouched.

- **Our cadence ceiling is deleted, not negotiated down**: `curator_catchup_pass_ceiling()`, its six
  call sites, the `catchup_remaining` countdown, `settings.CURATOR_CATCHUP_PASSES`, and the founder
  stack's declaration of `96` for its three celery lanes. It never bound the thing it was built to
  bound. Chained passes are capped by `ceil(86400 / turn_wall)` and at upstream's own 570 s wall that
  ceiling is 147 a day, while the busiest developer wikis add 2-5 million characters a weekday and take
  100-160 passes: the bound sat exactly where a real backlog needs to cross it, and four of the founder
  stack's five curator lanes were stuck at "no progress on a day it ran" while every gate read healthy.
  Raising it was not available either: it is derived from `FREE_CURATOR_RUNS_PER_MONTH`, so widening
  cadence by that route repriced free-tier accounts, which is the guard the fork exists to hold.
- **What upstream's adoption mechanism actually is**: the entitlement, re-answered at every hop
  (`_chain_permitted`, dispatch with `metered=False`). It is ours already, so the adoption costs a
  deletion and not a new gate. What bounds a day now is the endpoint: `CURATOR_DRAIN_MAX_CONCURRENT_TURNS`
  across the parts of a history drain and `_MAX_CONCURRENT_SCOPES` inside one pass.
- **Five of upstream's seven terms survived the merge; two were deleted on our-side reasons.** Kept:
  the tick is consumed and the pass queued **outside** the run fence (so a wall or crash cut cannot lose
  a scheduling day); `_consume_due_tick` answers eligibility only, never the pass itself;
  queued-behind-live-run requeue; the cron-interval grace in `_alert_stale_curators`; and the
  no-work-wasted term that refuses a chain whose cursor is empty. Deleted: the `catchup_remaining`
  parameter across four seams, and `_get_agent_cron_interval`'s use as a ceiling multiplier (kept where
  it is a floor and as the alert grace).
- **The alert grace is a translation, not a copy.** Upstream measures `max(STALE_CURATOR_HOURS,
  cron_interval + 24h)` against `curated_through`; here it is measured against `live_edge`, because a
  drain lane advances its watermark only on a completed part and upstream's bare watermark would call a
  lane that is reading right now "stuck".

**The fences: two key spaces, one kept.** Upstream's run fence is `agent-turn:scoped-curator-<id>` with
`AGENT_TURN_TIMEOUT_SECONDS + CURATOR_TURN_LOCK_GRACE_SECONDS`; ours is `scoped-curator-<id>` with
`turn_ceiling_seconds(agent)`, the same number the cut inside the generator is read from. The upstream
key and TTL are **declined**: this lane never reads `AGENT_TURN_TIMEOUT_SECONDS`, so the upstream TTL
would be a wall no code here measures, and its key lives in the chat-session turn namespace that
STAS-423/456 deliberately moved agent-run fences out of. The guarantee upstream describes is held and
is stronger on this box: a fence whose TTL is derived from the very ceiling that cuts the turn cannot
outlive the run it guards. Upstream's own three cadence tests were adapted onto our seams rather than
transcribed, and where they had to bend, the seam is named in the ledger.

**The one migration question, answered with numbers.** Upstream ships **250** files under
`backend/migrations/versions/`; all 250 are already inside our **272** by revision id and by filename
slug (a join that is numerically sorted, never lexicographic, stderr untouched). Our local tail
`0257`..`0278` sits strictly above their ceiling `0256` and is unbooked, `upstream_gate bookings` prints
`bookings current: 250 ids on refs/remotes/origin/main, highest 0256`, `python -m backend.migrations.check_heads`
prints `migration graph ok: single head 0278`, `shipped_revisions.json` was not rewritten, no ordinal
was renumbered, and the whole chain re-applies on a database created empty: `stas526_migrate` was created
and `python -m alembic upgrade head` ran it base-to-head with **rc=0 over 272 `Running upgrade` lines**,
ending at `0278`. The two files whose numbers
sit inside upstream's range (`0068`, `0070`) were renumbered long before this merge, in STAS-426, and
are listed for the record only. So: zero local migration content deleted, zero revision ids renumbered,
zero bookings edited.

**The eleven conflicts, with the side named per path.** The full ledger is the STAS-526 task document
`merge-conflict-ledger` (rows U1-U11, R1-R2, D1-D5); in short: `agent_service.py` keeps our rich
`mark_run_skipped(agent_id, reason, *, cost)` and loses upstream's `claim_catchup` with the cap it
claimed against; `scoped_curation_service.py` takes upstream's two-branch "skipped is not a failure"
rule but keeps our skip **call**; `scoped_curation_inputs.py` and `sprite_agent_service.py` are
no-ops-of-debt, both sides byte-satisfied (`LOCAL_STASH_API_URL` is present in upstream's blob, so that
AC needed no merge work at all); `conftest.py` takes upstream's `_FakeRedis.set` return contract, which
our own fence tests already required; `pyproject.toml` takes upstream's `0.1.494` and the GHCR pins with
it; `docker-compose.prod.yml` keeps our four `LOCAL_STASH_API_URL` lines and both attribution lines and
takes upstream's pins; `CHANGELOG.md` keeps both sides' entries; and the test files are where the two
sides' mechanisms had to be reconciled line by line. **One ledger row is corrected here**: it names
`queued_behind_live_run` as an upstream symbol, and it is not one, `git grep -c queued_behind_live_run
aa815f03a` is empty and none of the files #1297 touches names it. What was adopted is the behaviour, and
it is pinned by `test_catch_up_run_never_consumes_a_scheduling_tick` and
`test_a_catch_up_pass_queues_behind_a_live_run_instead_of_running_on_it`.

**Post-merge repairs this card owns** (a reference left dangling by a deletion, never a workaround, never
an assertion weakened): six call sites still named the deleted counter, four of them in files that never
reported a conflict, `test_curator_credit_metering.py` monkeypatched the gone `claim_catchup` and pinned
a `catchup_ceiling` gate case, and `test_selfhost_no_plan_gates.py` called `_run_curator_locked` with one
argument too many. Four progress-oracle fixtures had to seed a **non-empty** `curation_cursor`, because
upstream's kept term refuses a chain whose cursor is empty and the seed exists to trip `_chain_permitted`
only; measured, they queued zero passes before the seed. `test_a_personal_lane_carries_its_own_history`
pinned the `catchup_runs` counter, which no longer exists, and now pins the meaning that remains: a
drain lane's own row neither ends its chain nor collapses its plan into its own footprints.
`test_an_exhausted_catchup_bound_names_the_backlog_it_left_behind` is **deleted** with the warning it
pinned, because no code path emits that string any more; the deletion travels with the ceiling, not with
a loosened assertion. Two documents recited the deleted number and now recite the real bound:
`docs/running-stash.md` in three places, and `docs/testing.md`, whose cadence paragraph cited
`test_a_free_lanes_chain_...` (a test that does not exist in the merged tree) and now cites
`test_a_scoped_run_on_the_connected_box_costs_the_platform_nothing` for "the entitlement guard did not
move" and `test_catchup_passes_are_not_capped` for "the bound did not come back". `CHANGELOG.md`'s two
older Unreleased bullets that name the `default 8` knob and the per-day claim are left in place and
superseded by a new *Removed* entry that says so out loud, because both sides of the append-only file
survive and the falsehood had to be named somewhere. `uv.lock` is re-resolved with `uv lock` for each
version, never hand-edited.

**Release identity, both probes printed before either version was written.** `git ls-remote --tags origin`
carries `refs/tags/v0.1.494`; PyPI answers `0.1.492 -> 200`, `0.1.493 -> 200`, `0.1.494 -> 200`,
`0.1.495 -> 404`. So the merge commit carries upstream's identity byte-faithfully (`0.1.494`, six
`ghcr.io/fergana-labs/stash-{backend,frontend}:0.1.494`) and the **next** commit moves the lane to
`0.1.495`, the first number nobody has served. A trunk that declared `0.1.494` would declare a version
this machine cannot publish again: `publish.yml` fires on a push to main and PyPI refuses a duplicate
upload. **STAS-527 gets neither the `0.1.494` its intake names nor the `0.1.495` ruling 526/527 assigned it: this lane consumes `0.1.495`, so once it lands trunk itself declares that number. The ruling's own instruction is that 527's target is re-chosen by its own two probes at its own bump moment rather than carried on paper, and at that moment `0.1.496` is what they will name.** The plugin pair
moves together to upstream's `0.1.563` in both manifests and stays there: the plugin version space is
separate, and `plugins/tests/test_version_metadata.py` keeps the pair honest.

**Known reds this card does not own, reported not repaired.** (a) `npm ci` still fails in **both** web
projects on this lane with `Missing: sharp@ from lock file`, measured here rather than inherited: rc=1 in
`frontend/` and rc=1 in `www/` under `npm ci --dry-run`, from the `"sharp": "<0.0.0-0"` override at
`frontend/package.json:86` meeting a lockfile with no sharp entry, which is upstream's own release
artifact. (b) This merge's input set contains **zero** web files:
`git diff --name-only refs/heads/main HEAD | grep -c '^frontend/\|^www/'` prints **0**, so the web
suites' verdict is `refs/heads/main`'s verdict, byte-for-byte, and the STAS-439 record carries what that
verdict is. (c) `cli/tests/test_hook_cli.py::test_a_green_hook_run_records_no_success_for_work_it_did_not_do`
is red on this box and is not this merge: the lane changes one byte of anything the test reads (two
version strings in JSON manifests), and re-run with trunk's `0.1.560` in both manifests it fails
identically. Its cause is machine state: the test remaps `PLUGIN_DATA_DIRS` but not `HOME`, and this box's
`~/.stash/config.json` carries a real `base_url` and `api_key`, so the hook does have somewhere to send
and does write a status file. Measured with an empty `HOME` the same dispatch exits 0 and writes nothing.
A follow-up card should fake `HOME` in that test; this one does not touch `cli/`.

**The green set, as measured on this box.** `ruff check backend/ cli/` and
`ruff format --check backend/ cli/` clean; `plugins/tests` **429 passed**; `cli/tests`
**751 passed, 1 failed** (the (c) red above); `backend/tests/test_agent_schedule_alerts.py`
**62 passed**; `backend/tests/test_scoped_curation.py` + `test_selfhost_no_plan_gates.py`
**93 passed**; the release and plugin identity set (`test_docker_release_contract`,
`test_uv_lock_version_parity`, `test_version_metadata`, `test_founder_deploy_pin`) **14 passed**;
`python -m backend.migrations.check_heads` and `python -m backend.scripts.upstream_gate bookings` both
green; `pytest --collect-only backend/tests` **2534 tests collected, zero errors**; the whole backend suite
`TEST_DATABASE_URL=postgresql://stash:stash@localhost:5432/stas526_test .venv/bin/python -m pytest
backend/tests -q` **2532 passed, 2 skipped, zero failed** in **2663.86 s** (44 min 23 s), `pytest_exit=0`, `FAILED`/`ERROR` lines in the log: **0**, wall epochs `1796148243` -> `1796150918`, coverage 85.93% over the 78% floor under a load average of 25-37 (one sibling lane has held its own full
backend suite on this box for over a day, so the precedent's 1593 s at load 15 is the floor, not the
expectation). Every one of those ran against a card-owned database created for this card; `DATABASE_URL`
was pinned in the same invocation, so nothing could reach another server.

**The third party, which is not trunk.** Binding ruling `RULING STAS-526: the semantic centre has THREE
parties` (artifact `b5acd1be`, 13:47Z) arrived after the ledger was published and names
`refs/heads/fusion/stas-511` (`6d31374ed`, seven commits, 34 files, +2770/-299, carrying migration `0279`)
as a second party on our side of three of the eleven paths, unlanched, so trunk is not the whole of "our
side". Its overlap census is short by three: measured against this lane's delta the intersection is **six**
paths, because this lane also edits `backend/tests/test_curator_credit_metering.py`,
`docs/running-stash.md` and `docs/testing.md`, all three of which 511 edits too. The three sides per path,
and what each chose, are the task document `merge-conflict-ledger-third-party` (T1-T6), written there
rather than appended because `merge-conflict-ledger` is CAS-published and truncates on read: retyping
another agent's adjudication in order to append a section is the loss that ledger exists to prevent.
**Applicability, measured, which is what that ruling asks for:** `git merge-tree --write-tree b6f2222ed
refs/heads/fusion/stas-511` exits **0** with zero conflicted paths (candidate tree `ccee1847f`), so the
one-codepath verdict leaves 511's delta applicable: its metering claim is about WHICH credential a run
dials, this deletion is about HOW MANY passes a day may run, and 511's own new test sentence routes
through `_chain_permitted`, the one gate this lane did not touch. On the current tip the same probe exits
**1** with exactly one conflicted path, `docs/testing.md`, and it is adjacency, not contradiction: this
lane rewrote line 205 of a markdown table (the alerts row that recited the deleted ceiling) while 511 adds
rows at 201/206-207/215-216, and git calls touching lines one conflict. Both sides' content stays; the
resolution is keep both, byte for byte. This lane lands first because the reference-transaction hook
refuses every `main` advance while the gate is false, so that one-hunk re-resolution belongs to 511's
landing leg, on 511's side. Per the ruling's instruction 3 nothing here touched that lane, its worktree, or
its session: `git show`, `git diff`, `git merge-tree`, no ref written. Its migration `0279` is unaffected,
since this lane changes zero files under `backend/migrations/` and the merged head is `0278`.

**Ledger records.** `merge-conflict-ledger` (revision 1) holds the hunk-level detail: U1-U11 with
adopt/decline and a reason per delta, the seven call sites of the deleted ceiling before and after, and the
reconciled `_queue_curator_catchup` condition. Its path-level CSV is artifact
`24344192-52d0-4c9b-990f-8b53196b76d3`: declared header `path,upstream_intent,our_intent,verdict,reason`,
exactly 11 rows under `csv.DictReader`, and a verdict vocabulary of three tokens the ledger already uses,
`adopt`, `adopt+decline`, `keep-both`. One U-row is corrected here, and in the third-party document: **U11's
`queued_behind_live_run` is not an upstream symbol** (`git grep -c queued_behind_live_run aa815f03a` prints
nothing and no file #1297 touches names it); the behaviour was adopted and is pinned by
`test_catch_up_run_never_consumes_a_scheduling_tick`,
`test_a_catch_up_pass_queues_behind_a_live_run_instead_of_running_on_it` and
`test_a_catchup_run_terminates`. The verdict itself does not change.

**Landing, the open leg.** `refs/heads/main` is held by a checkout (`git worktree list` prints
`/home/schindler/git/stash` on `branch refs/heads/main`), so AGENTS.md decides: the ref must not be
advanced from a linked worktree while a worktree holds it, and the handover is the deliverable.
Forwardness holds, so it is a pure formality: `git merge-base --is-ancestor refs/heads/main
refs/heads/fusion/stas-526` exits **0**. The operator command, with its expected-old value:

```
git update-ref refs/heads/main "$(git rev-parse refs/heads/fusion/stas-526)" 10e54ed57d375580fb6a1bcead3056db2af436c3
```

The expected-new value is read from the lane ref rather than transcribed, because this record is committed
into the lane it names. Read `git rev-parse refs/heads/main` before and after the write; those two SHAs
are the proof. Because the write lands while the trunk's own checkout holds the branch, that checkout
then sits behind its ref and reads the difference as a huge revert of work that already landed (STAS-424's
phantom); reconcile it with `git restore --staged --worktree --source=HEAD .`, the source named rather
than assumed, and only after the same `status --porcelain` came back empty *before* the write. A dirty
trunk checkout is a STOP-and-report condition, not a cleanup. After the write, `upstream_gate check`
prints TRUE and the daily job stops refusing to start.

**After this lane lands, two follow-ups are owed, and neither is a defect in it.** STAS-527's number, which after this
lane can only be re-probed (see *Release identity*), and the founder-stack follow-up named below. And the founder stack's cadence declaration is gone with the setting it declared, which means
STAS-490's "the founder stack raises its own cadence to 96" contract is retired: its evidence now has to
be the endpoint-concurrency knobs, not a pass count.

**Note:** this repo has no tooling that consumes `.changeset/`; `CHANGELOG.md`'s Unreleased entry is the
authoritative release note. This file is the absorption and survival record the merge owes.
