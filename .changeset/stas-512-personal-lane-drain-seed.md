---
"stash": patch
---

A personal wiki lane more than one window behind now enters drain mode by itself,
and a drain part the wall cuts no longer ends its own chain.

**What users get:** every scheduled dispatch of a personal curator — the nightly
tick included — asks one measured question before it runs: is this lane's oldest
UN-CURATED feed event at or below `now - CURATOR_DRAIN_PART_HOURS`? If it is, the
lane is seeded a forward drain and works its backlog in parts from then on. The
drain is rooted at the lane's own watermark, never at `DRAIN_BEGINNING`, so years
the wiki already holds are not re-read and re-written. The threshold is the number
the plan is already cut at, so no new setting is introduced. A lane inside one
window keeps the plain watermark path and prints one INFO line naming the instant
it measured (`oldest=`) and the threshold it failed, so "this lane is not behind"
is a readable decision rather than a stall. A folder-bound lane's answer comes from
its folder's feed and nothing else.

**What was fixed alongside it:** two defects that would have left the lanes stuck
even after they entered drain mode. (1) A part the row's wall cut re-enters the
catch-up chain that already exists, whose progress gate now reads a SIBLING slot's
committed edge — previously the gate compared the whole `drain_cursor` jsonb, which
`claim_drain_part` also writes `claim_expires_at` into, so a bare claim looked like
progress while a sibling's commit did not reliably count as any. (2) The re-armed
pass is a catch-up pass and so spends its durable per-day claim: `catchup_runs`
moves, which is the counter that sat frozen at 1 on all four founder lanes while
their backlogs grew.

**What did not change:** no cadence, cost gate, or ceiling moved. A day remains
`CURATOR_CATCHUP_PASSES` passes per lane and `_chain_permitted`'s refusal of a free
lane's next paid pass is untouched. The first tick that opens the door is no exception
to that bound: it cuts at most `2 * CURATOR_DRAIN_MAX_CONCURRENT_TURNS` windows (6 at
the default 3, and the founder stack sets neither), which is the planning gate the
coordinator already refuses past, and the endpoint gauge already refuses to run more than
`CURATOR_DRAIN_MAX_CONCURRENT_TURNS` of them at once (`guard=endpoint_pressure`). A lane
that spent one pass a day can therefore spend a gate of them behind that tick — real model
calls on the operator's own key, inside the cadence the operator already declared, and no
wider than the backfill button already lets a lane run. The tick that seeds spends no model turn
of its own and charges exactly one `month_run_count`, the one its dispatch already made.
`_chain_permitted` remains the only chain (no second chain, ceiling, or `remaining`
was invented for a cut part), and a cut part that followed no commit anywhere still
halts at `guard=no_progress`. The developer console's full-history backfill keeps
its whole-corpus seed: the door skips a dispatch that asked for `full_history`
rather than quietly shrinking the backfill a human ordered.

**Ruling, recorded (why forward and not a descent):** the scoped lane's seed shape — a
descending plan published by pruning — was rejected for this lane because publishing a
part's report is the scoped writer's job and nothing else: `prune_published_part` is
called only from `scoped_curation_service` (its two pass bodies), so a personal writer
would never move `plan.published`, and `drain_composable_parts` folds only the
contiguous `done` prefix counted from the OLDEST slot, so a newest-first plan would
strand every report until each cut batch bottomed out and would then hand the wiki newer
knowledge before older — the arrival-order accident STAS-461 forbids. A forward plan
rooted at the watermark keeps the existing fold order, per-window commits, and one
codepath.

**Deviation from the plan, recorded:** the door does not seed `target=oldest`.
`cut_drain_part` refuses a window whose `from + part_hours > target`, so a literal
`oldest` target would plan nothing at all and the trigger would not fire. It seeds
`floor=watermark, target=drain_seam_target(watermark, part_hours, now)` instead, so
the first window is exactly `(watermark, watermark + part_hours]`.

**Note:** this repo has no tooling that consumes `.changeset/`; `CHANGELOG.md`'s
Unreleased bullet is the authoritative release note.
