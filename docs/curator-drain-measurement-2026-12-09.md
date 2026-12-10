# Curator drain re-measurement, 2026-12-09 (STAS-539)

Snapshot read timestamp: **2026-12-09T22:02:08Z**.
Windows fixed by the ripeness gate (clock 2026-12-09T21:53:58Z >= 2026-12-07T10:00:00Z):
pre-change = whole UTC days 2026-11-28..2026-12-04 (7 days); mixed day 2026-12-05
excluded from every ratio; post-change = whole UTC days 2026-12-06..2026-12-08 (3 days);
partial day 2026-12-09 reported separately.

## 0. Identity block and the findings that change the question

Stack at read time: backend/worker/heavy-worker/beat/frontend on
`stash-backend:main-8ab8807a-pi`, frontend on `stash-frontend:main-8ab8807a`;
sync-worker on the OLD `main-7b043f9c-pi` (runs no curator work); postgres/redis up since
2026-12-02. `alembic_version = 0279`. Trunk tip `8beee9974`, 11 commits over pin `7b043f9c`.
`MAX_PASS_INPUT_CHARS = 8192` identical at pin and at HEAD.

1. **The stack was redeployed 2026-12-09 20:25 UTC — after the measurement window closed.**
   `deploy/main` reflog: `7b043f9c` live from 2026-12-04 16:37 +0100 until 2026-12-09
   21:31 +0100, so the post-window ran entirely on the pinned configuration the baseline
   assumed; durable-table measurements of that window are valid. The redeploy carries
   STAS-555 (coordinator drain hand-off, fixes the fence defect below), STAS-538 (scoped
   curator lanes on a deployment-named model endpoint), and ops commit 8beee9974
   (heavy-worker `--concurrency` 2 -> 6, operator order 2026-12-09). The measured window
   therefore describes a configuration that no longer runs.
2. **The window was dominated by a structural defect, not by either knob.** The four
   folder lanes accumulated 221 (rozvrh), 229 (RunFusion), 100 (saneca), 234 (test_banks)
   `failed|error` meter rows, every one `committed=false` — the STAS-555 pattern: beat
   ticks on planned-drain lanes falling to the serial path, burning a write phase, dying
   at the advance_drain fence. On 12-08 the heavy pool ran 1.96 of its 2.0 available
   slot-days (98% saturated) on these doomed turns. Fixed 2026-12-09 20:25 UTC; post-fix
   part runs are `metered=False` (invisible to the meter).
3. **The wall the scheduled runs actually cut at was 1470 s, not the row's 1410 s.**
   `worker_turn_ceiling_seconds()=1500`, `RUN_COMMIT_RESERVE_SECONDS=30`, rows at
   `turn_timeout_seconds=1440` -> `run_wall_seconds()=1410`. But post-window ceiling-cut
   rows show `max_wall=1470` (deployment default): the scheduled path dials the account
   default, not the lane pin (STAS-552, unfixed).
4. **`CURATOR_DRAIN_PART_HOURS=1` is held by every process — the plans were re-cut at
   1-hour granularity, against the intake's stay-at-24 decision.** All six live plans read
   `part_hours: 1`. The baseline's parts figures (rozvrh 23/26 at 24 h) are void; rozvrh
   now reads 141/147 at 1 h slots. The re-cut happened after 2026-12-05 10:00; its exact
   time is NOT measurable (container logs wiped by the 2026-12-09 recreation; parts carry
   no commit timestamp).

Log-pattern counts (clamp lines, guard lines, forfeit lines, pass lines) are NOT
measurable for the window: two container recreations (2026-12-05, 2026-12-09) wiped the
logs. The meter (`agent_run_accounts`), `curator_pass_samples`, the `agents` rows, and
the backlog reads are durable and were used instead.

Knobs held: `CURATOR_DRAIN_MAX_CONCURRENT_TURNS=6` in printenv of beat, worker,
heavy-worker, backend; `CURATOR_DRAIN_PART_HOURS=1` likewise; folder rows ceiling=1440
wall=1410; Memory/External deployment default.

## 1. Six-lane snapshot (read 2026-12-09T22:02:08Z) vs baseline

Baseline sources: A = intake 2026-12-05 10:00Z; B = STAS-537 same morning (pre-change).
Deltas are compounds of consumption and new inflow; for Memory the position semantics
changed when its drain plan was cut.

| Lane | Pending distinct (base -> now) | Watermark / live position (-> now) | Parts done/total (base -> now) | Pages since change (all-time) | last_run_error |
| --- | --- | --- | --- | --- | --- |
| Memory curator (scoped) | 965364 -> **55506** | 2026-08-10 -> drain position **2026-11-24 13:04Z**, draining, oldest_un_read 2026-11-24 | 0/7 -> **0/13** | 11 (26) | "unhandled errors in a TaskGroup (1 sub-exception)" — failed 2026-12-09 09:58Z |
| External wiki curator (scoped) | 16721 -> **0** | 2026-08-22 -> **2026-12-08 05:56Z**, not draining | none -> **none** | 0 (9) | (empty; 12-09 skip reason no_changes) |
| Wiki RunFusion | 322132 -> **342105** (+19973) | 2026-09-07 -> **frozen**, draining | not reported -> **0/12** | 6 (6) | (empty; ran 21:45Z) |
| Wiki saneca | 278516 -> **278797** (+281) | -> **2026-09-01 08:30Z frozen**, draining | 0/6 -> **37/49**, claims_live=12 | 14 (16) | (empty; ran) |
| Wiki test_banks | 36559 -> **36741** (+182) | -> **2026-09-18 08:58Z frozen**, draining | 2/8 -> **54/66**, claims_live=12 | 11 (11) | (empty; started 21:56Z, run in flight) |
| Wiki rozvrh | 3694 -> **4673** (+979) | -> **2026-11-04 01:43Z frozen**, draining | 23/26 -> **141/147** (1 h re-cut; baseline void) | 13 (13) | (empty; ran 21:45Z) |

Pages: 81 distinct curator session-attributed pages (baseline 36) of 476 total pages
(baseline 245); last curator write 2026-12-09 20:25:14Z. Named limit: a drain part's own
report page mints no run session, so the session-prefix count is a floor
(docs/page-provenance.md).

External anomaly: pending reached 0 with zero committed passes since 12-04 (no
`local:external` samples after 2026-12-04), zero pages since the change, and one `ran`
meter row on 12-08 with wall 0.0 s and no characters. The position advanced ~3.5 months
without curation work. Candidate mechanisms: a forfeit/no-input resolution stepping the
watermark, or the share-wiki eligibility scope changing. Not resolvable from the reads
available; reported as an anomaly, not a curation success. External inflow is NOT
hand-measurable (share-wiki scope, not a folder).

Route cross-check `GET /api/v1/me/curators`: not performed — the founder API key is not
present in the backend container's environment; the direct `curator_readout` calls above
are the product's own reads.

## 2. Throughput in the three units

### Turns per day (meter, measured rows; personal + part summed)

| Lane | Pre mean (7 d) | Post mean (3 d) | Ratio |
| --- | --- | --- | --- |
| Memory | 2.71 | 3.33 | 1.2x |
| External | 0.57 | 1.33 | 2.3x (4 turns total — noise) |
| rozvrh | 1.14 | 56.3 | 49x |
| RunFusion | 1.43 | 66.3 | 46x |
| saneca | 1.57 | 45.3 | 29x |
| test_banks | 1.71 | 59.0 | 34x |
| folder total | 5.85 | 226.9 | 39x |

Cross-check (run sessions per lane per day from history_events): 12-07/12-08 sessions
rozvrh 120/175, RunFusion 63/108, saneca 80/104, test_banks 128/177 — same direction and
magnitude (sessions over-count via `-digest` twins; scoped lanes mint no sessions, so the
meter is authoritative there). Sources agree.

Composition warning: >90% of post-window folder-lane turns are `failed|error` fence rows
(all `committed=false`). Productive (`ran`) turns per day, folder lanes: pre ~4.3 total
-> post rozvrh 0, RunFusion 8.0 (24 part turns on 12-08 only), saneca 0, test_banks 0.

### Committed passes per day (curator_pass_samples, route-level LOWER bound)

`local:internal` (four folder lanes + Memory share the key): pre 24 samples / 7 d =
3.43/day; post 50 samples / 3 d = 16.7/day; ratio 4.9x — doubled at route level, with
two caveats that bar a per-lane verdict: all 50 post-window samples fall in ONE burst,
2026-12-08 09:59–12:10 UTC (12-06 and 12-07 have zero committed passes); and the
meter's part-completion flag (`committed = through.at >= slot_to`,
agent_schedules.py:1018) shows zero completed part turns on every folder lane in the
post-window. Per-lane committed-pass verdict: not answerable, leaning no.

`local:external`: pre 7 samples (11-30..12-04); post 0 samples.

### Characters per day

Handed (meter, folder lanes): pre ~23,000/day total -> post 1,374,429/day total
(rozvrh 377,133; RunFusion 445,400; saneca 147,456; test_banks 404,440) — but the bulk
was handed to turns that committed nothing.
Committed (samples): pre 179,286 chars / 7 d = 25,612/day -> post 236,747 / 3 d =
78,916/day; ratio 3.1x.

### The identity, filled with measured numbers (post-window, folder lanes combined)

`characters per day = turns per day x passes per turn x characters per pass`

- turns/day = 226.9 — the factor the ceiling/dispatch raise moved (inflated by doomed turns);
- committed passes/turn = 16.7 / 226.9 = 0.074 (pre 0.59) — the factor the defect crushed ~8x;
- characters/committed pass = 4,735 (12-08 mean; pre 7,470) — the factor the clamp bounds;
- check: 226.9 x 0.074 x 4,735 ~= 79,400 ~= measured 78,916. Identity holds.
- Mixed day 12-05 (excluded from ratios): rozvrh 1 committed part turn (24,576 chars),
  test_banks 3 (122,880).

## 3. Price, clamp, wall

`curator_calibration.price(key)` answered the way the product reads it:

- `local:internal`: **0.0320 s/char, source=measured**. Newest-12 window 2026-12-08
  11:39 -> 2026-12-09 10:11, max 0.0320, min 0.0010.
- `local:external`: **0.0528 s/char, source=measured** (6 samples, 11-30..12-04).
- Discrepancy resolved: 0.044 (STAS-537), 0.0696 (intake), and 0.0320 (now) are the SAME
  rule — MAX over the newest 12 samples — read at three different times. What `price()`
  answers today is 0.0320 measured. The price is falling on its own.

Clamp arithmetic with the measured price (wall 1410, reserve 30):

- wall affordance before the constant: (1410 - 30) / 0.0320 = **43,125 characters**; the
  constant hands 8,192.
- the clamp's bite: 8,192 x 0.0320 = **262 s of the 1,410 s wall** (570 s at the intake's
  0.0696).
- the clamp stops binding only at price >= (1410 - 30) / 8192 = **0.168 s/char**. Measured
  0.0320 < 0.168, so the clamp IS binding — corroborated durably: samples sit at exactly
  8,192 chars repeatedly.
- Option A headroom at current price: 43,125 / 8,192 = **5.3x** before the wall binds
  again; 1.0x once price >= 0.168.

Wall distribution (`ran`, non-estimated): post-window medians 30–63 s on folder lanes —
far below the wall; storm turns died at the fence before reaching any wall. The wall
itself bound pre-storm on the personal lane: ceiling-cut rows saneca 79 (avg wall 1,424),
RunFusion 17 (1,343), rozvrh 15 (1,322), test_banks 11 (1,258); post-window ceiling cuts
ran at wall 1,470 (deployment default).

## 4. Named bounds per lane that did not double

1. **Refused, not slow** — MEASURED for External (6 `error` + 3 `no_credential` + one
   0-second `ran`; excluded from the doubling verdict). Partially for Memory (3
   `no_credential` skips 12-05..07, but 20 `ran` rows). STAS-538's scoped-endpoint fix
   deployed 2026-12-09 20:25 UTC; unmeasurable inside the window.
2. **Pool-bound** — MEASURED, dominant bound of the window. Heavy lane
   `--concurrency=2`, one replica. Turn-seconds per day: 12-07 = 148,946 (1.72
   slot-days), 12-08 = 169,075 (1.96 of 2.0, 98% saturated). The 3->6 gauge fan-out and
   max_open 6->12 doubling could not buy throughput while two slots were filled with
   fence-doomed turns. (Concurrency is now 6 — a third lever, pulled today, after the
   window.)
3. **Gauge-bound** — NOT MEASURABLE for the window (logs wiped; gauge refusals happen
   before dispatch). Current: saneca and test_banks hold claims_live=12 = max_open fully
   open post-fix.
4. **Dispatch/chain-stalled** — MEASURED: `already_running` skips rozvrh 17, RunFusion 13,
   saneca 23, test_banks 14. Error-storm onset: rozvrh and test_banks from 12-05,
   RunFusion and saneca from 12-07.
5. **Wall-cut before commit** — MEASURED: saneca is the one lane with a material wall-cut
   count (79 ceiling rows, avg wall 1,424 — wall-bound pre-storm).
6. **Grant-starved / out-supplied** — inflow MEASURED (identity tuple + eligibility
   clause + folder EXISTS, 2026-12-05 10:00Z -> 2026-12-09 22:02Z): rozvrh 979,
   RunFusion 9,995, saneca 281, test_banks 182 new distinct events. Pending deltas equal
   inflow EXACTLY on rozvrh, saneca, test_banks -> net consumption zero on those three
   lanes. RunFusion's delta (+19,973) exceeds measured inflow (9,995) — reported as-is
   (the bounded count does not apply the canonical-row anti-join; on re-pushed folders
   consumed can read negative, a re-push finding). Forfeit/no-passable-part lines: not
   measurable. External inflow: not measurable.

## 5. Wiki RunFusion, carried over from STAS-537

Shape: **(b) passes with committed=false — in two sub-shapes.** December meter
re-derivation (raw `month_run_count=22` is stale-anchored and meaningless): 331
resolutions — 229 `error` (fence, cut=false, committed=false, 1,811,336 chars handed,
12-07 01:59 -> 12-09 20:20), 59 `ran` uncommitted, 17 `ceiling` (cut=true,
committed=false, avg wall 1,343), 13 `already_running`, 3 `unresolved`, 2 `no_credential`,
8 estimated. Committed rows this month: zero. Position frozen (watermark and drain
position 2026-09-07 11:20Z, parts 0/12, pending +19,973).

The "0 pages" claim is now stale: RunFusion wrote 6 session-attributed pages since
2026-12-05 10:00Z (a floor), written during write phases of turns that then died at the
fence. The lane's failure in the window was NOT the wall alone (17 cuts, secondary) and
NOT the clamp; it was the fence defect (primary) plus part slots that never completed. A
bigger clamp would have bought this lane nothing in the window. STAS-555 removes the
fence failure; at read time RunFusion has a live part task (20260907T202054,
`metered=False`) and ran at 21:45Z.

## 6. Decision brief — one question, both levers costed, no recommendation

What the window proved: the two knobs moved turns (29–49x on folder lanes) and
route-level committed throughput (passes 4.9x, committed characters 3.1x), but per-lane
committed passes did not double (zero completed part slots per lane in the meter; the
route-level doubling is one 2-hour burst on 12-08), and the window's dominant bound was
neither knob — it was the STAS-555 fence defect saturating a 2-slot pool (98% on 12-08),
fixed 2026-12-09 20:25 UTC together with STAS-538 and heavy concurrency 6. Net
consumption on rozvrh, saneca, test_banks was exactly zero.

**Option A — configurable clamp per lane (A/B on rozvrh first).** Measured cost: UNBUILT
(no `CURATOR_MAX_PASS_INPUT_CHARS` in config.py). At the measured price 0.0320 s/char the
wall affords 43,125 chars/pass against the clamp's 8,192; headroom 5.3x before the wall
re-binds; the clamp stops binding entirely at price >= 0.168, and the price has been
falling on its own (0.0696 -> 0.0320 in four days). In-window evidence that A alone would
not have fixed rozvrh: its 221 error rows were fence deaths with committed=false, not
grant-sized failures; its ran-turn walls (median 30 s) never approached the wall.

**Option B — recent-days window on saneca and RunFusion.** Measured cost: a 30-day
window (cut at 2026-11-09) drops 309,232 of 309,807 distinct folder events (99.8%) for
saneca and 281,993 of 380,106 (74.2%) for RunFusion from curation forever — a policy
loss, not just a throughput choice. Recent inflow to keep: saneca 62 events/day,
RunFusion 2,221 events/day. The throughput gain is NOT measurable inside the window:
both lanes committed zero part slots in it.

**The question for the operator:** which lever do you pick — A (configurable clamp, A/B
on rozvrh first) or B (30-day recent window on saneca and RunFusion) — given that the
measured 48 h window was dominated by the now-fixed fence defect and a saturated 2-slot
pool, the clamp's bite is halving as the price falls, and neither lever addresses the
scoped-lane refusals STAS-538 just deployed a fix for?

Caveats that travel with this brief: (1) the window describes a configuration that no
longer runs — a clean re-measurement needs a fresh 48 h window starting from the
2026-12-09 20:25 UTC redeploy; (2) post-fix part runs are `metered=False` (STAS-555
coordinator path), so `agent_run_accounts` will UNDERCOUNT the next window's turns —
future measurement must lean on samples, part state, and page edits; (3) all log-pattern
counts are unavailable for the window; (4) the parts baseline (rozvrh 23/26 at 24 h) is
void — every live plan now reads part_hours=1 and the re-cut instant is not recoverable.
## Postscript (added 2026-12-10, meter read 2026-12-10T10:50Z)

A follow-up session re-verified the identity block of Section 0 (clock
2026-12-10T10:48:42Z; images, `alembic_version=0279`, the deploy reflog
timeline, and both knobs all match) and measured the first post-fix scoped-lane
shape from `agent_run_accounts` (2026-12-09 20:25Z -> 2026-12-10 10:50Z):
16 `skipped|no_credential` Memory rows and one `failed|ceiling` row
(cut=true, committed=false, `wall_seconds=570`), zero External resolutions.
The 570 s wall is below both the folder wall (1410 s) and the deployment
default (1470 s); the source of that 600 s-class ceiling is not identified by
this read (the Memory rows carry `turn_timeout_seconds=NULL`). STAS-538's
endpoint fix is deployed, but the scoped-lane refusals it targeted have NOT
lifted on this evidence, and the one scoped turn that ran was cut at the
ceiling before committing. The decision brief's scoped-lane caveat stands.

## Closing pointer (added 2026-12-10T17:40Z)

The latest complete decision brief is the task document `decision-brief`
(revision 3, saved 2026-12-10T16:23Z, snapshot read 2026-12-10T16:10:55Z).
It refines the window used here: POST-clean becomes 2026-12-06T00:00Z through
the 2026-12-09T20:25:31Z redeploy (3.851 days) instead of the three whole days
2026-12-06..2026-12-08 used in Section 3 of this file, and its committed-turn
verdict for the clean knob window is zero commits on every folder lane. The
measurement record in Sections 1-6 of this file stands as of its own read
timestamp 2026-12-09T22:02:08Z; where the two differ, the task document is the
newer read and this file the committed measurement record. The operator pick
between Option A (configurable clamp, A/B on rozvrh first) and Option B
(30-day recent window on saneca and RunFusion) is still open.
