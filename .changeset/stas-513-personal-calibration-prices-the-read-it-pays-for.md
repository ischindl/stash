---
"stash": patch
---

A personal curator pass now prices the phase its character grant pays for, on both shapes, and
migration `0277` discards every sample taken before that unit existed.

STAS-500 closed the wall-cut half of this and named the rest as deliberate: "A pass that committed
still files the characters it read over the run's own wall, exactly as it did, by the operator's
direction — that row is a mixed figure on purpose and this change leaves it where it stands." This
change overturns that residue. The direction behind it was STAS-497, which has since landed and
closed the wall problem it was deferred to, so the mixed figure was no longer waiting on anything —
it was just still pricing the lane.

The mixed figure was not a rounding error, it was the lane's price. A personal run is two model
turns inside one wall — a digest reads, then the wiki writer writes — and the grant is sized from
`wall - PERSONAL_WRITE_RESERVE_SECONDS`, so the writer is deliberately not bought by the characters
it shares a wall with. The committed row filed that whole wall anyway, and `curator_calibration.price`
answers the MAXIMUM of its last 12 rows, so the dearest mixed row IS the lane's rate for its whole
window. On the founder's `local:internal` key that made 0,2086 s per character the price of a
character while the lane's own digest phases measured 0,0585 to 0,1107, and an 870 s wall bought
2 732 characters. Read on the live lane on 2026-11-24, that window's dearest row is worse than the
intake's figure — 63,09 s per character, and `personal_budget_of` answers it by refusing to price at
all (`has no priced part: its 870s wall … the smallest pass needs 24257.0s at the priced 63.09111s
per character (measured); the run reads its whole feed and reports its own cut`), which is what a
maximum does with a row it cannot discount.

What changed:

* Both shapes of `_sample_personal_pass` now take one measurement — `sprite_agent_service.read_phase_seconds`,
  the digest session's span on a lane with a digest model, and on a single-phase lane the run's one
  turn, which IS the read there. The `wall` argument is gone from the sampler entirely; no caller
  passes a wall-shaped number any more. The two shapes still differ in their denominator alone: a
  committed pass files those seconds over the characters it read, a wall-cut pass over the grant it
  was handed and committed none of.
* `_log_personal_pass` prints that same float as `priced_seconds=`, so the meter line and the row
  share one source and the bracket line's `wall=` — which is the whole run — stops being mistaken
  for the row's twin. Nothing was added to `curator_pass_samples`: one unit, one codepath.
* `input_budget` says its own name when `MAX_PASS_INPUT_CHARS` is what bound a grant. The ceiling
  stays 8 192, the floor and the refusal are untouched, and only the silence was the problem.
* Migration `0277` empties `curator_pass_samples`. It had to be the whole window: the table carries
  arithmetic only — no session, no lane, no run stamp — so a mixed-unit row is byte-indistinguishable
  from an honest one, and a maximum makes one survivor decisive. Its `downgrade()` is an honest no-op.

What the founder lane should answer after the next deploy, at its own measured rates: the same 870 s
wall buys 6 109 characters at 0,0933 and 5 149 at 0,1107, and the ceiling's 8 192 (clamped from
9 743, with a log line saying so) at 0,0585 — against the 2 732 the poisoned rate was handing it. This
is the arithmetic plus its tests, not a reading: the containers run the images `refs/heads/deploy/main`
names, so the live `price` movement and a re-read of the lane's band arrive on the deploy leg, not
here. The first pass after the purge is priced at the `local:internal` seed, 0,12, which is dearer than
every honest row — the one-pass direction is a smaller grant, never a runaway one.

The purge's own effect was measured on a copy, never on the founder database: the lane's real newest
twelve rows were replayed into a throwaway database at `0276`, where `price` answered 63,09 s per
character and `input_budget` refused the pass; `alembic upgrade head` then ran `0276 -> 0277`, the
table counted 0 rows, and the lane went back to its seed (grant 4 750) and, after one honest row of
the kind this patch files (213,4 s over a 2 732-character grant, 0,0781), to 7 298 characters. The
mixed-unit row was never the only thing that lane had to lose.

Two things this leaves standing on purpose. A lane whose `agents.digest_provider` is NULL has one turn
that both reads and writes, and it keeps filing that turn's span: the write facet is a separable
object only where a digest session exists, so a row that subtracted a writer there would price a
phase that never happened — though the 270 s write reserve is indeed subtracted from a lane with no
separate write phase, and that unfairness is not fixed here. And the key is still
`route_class:curator_wiki` for both lanes, so a scoped pass's row can outprice every honest personal
row in the window; its write is inside the turn its grant pays for, so it is not the same defect, but
the honest remedy is a key per unit and that is an operator decision, not this patch's.

One hazard outlives this patch and the reading above names it: a pass whose feed was starved — the
founder lane committed 8 characters on 2026-11-24 and 12 the day before — files an honest read-phase
number over almost no characters, and a maximum over twelve passes turns that single starved pass into
the lane's price for twelve more. The sampler's guard is `characters <= 0`, so a pass that read 8
characters teaches the lane. STAS-495 is the card standing on that class and it is decisive here:
migration `0277` runs once and cannot be re-run, so the first starved pass after the purge holds the
window dear with no migration left to reach for. The remedy — a floor of material a pass must read
before it is allowed to teach, or a statistic other than the maximum — is not this patch's to pick.

The honest grant is 2-3x today's, so the writer inherits 2-3x the material at an unchanged 270 s
reserve. The plausible new failure is a wall cut inside the writer on the founder lane — a truer
failure than the current one, since a cut now files the digest's own seconds and no longer inflates
the price, but it can lower nightly success before it raises throughput. The first post-deploy cut
should be reported, not answered by dialing the reserve.
