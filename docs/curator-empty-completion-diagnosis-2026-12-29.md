# Founder curator part-turn empty completion: diagnosis and final outcome evidence, 2026-12-29 (STAS-569)

Final read timestamp: **2026-12-29T12:00:27Z** — the full 24.1 h window after the fix went
live on the founder stack (deploy 2026-12-28 11:53 UTC: `stash-backend:main-167caeae-pi`
with `LOCAL_OUTPUT_CEILING_TOKENS=32768`, STAS-570). All figures measured read-only from
`agent_run_accounts`, `agents`, and `stash-heavy-worker-1` logs; full working notes live in
the STAS-569 task documents (`verdict` rev 3, `step7-checklist` rev 5).

## The defect

Backlog curator lanes (saneca, RunFusion) failed ~9-30 part turns/hour for 48 h straight with
the pi empty-completion signature `finish_reason=length, output=1, reasoning=0`
(`agent turn failed: pi produced no answer content`), while drain/curated watermarks sat
frozen despite ~30 commits in the window. Personal `runsHealth` lanes on the same endpoint
appeared healthy.

## Root cause (verdict: endpoint/model side, Branch C — no repository code change)

1. **The asymmetry premise was false.** Only saneca and RunFusion dial the local endpoint at
   all; the "healthy" rozvrh and test_banks lanes have zero dialing lines. There was no
   healthy pi turn on the endpoint to compare against.
2. **Controlled probes stayed healthy at every prompt scale** (small, logged-scale, and
   feed-ceiling prompts, 5-10 calls each, all `finish_reason=stop`). The failures are
   content-dependent stochastic model behavior on real curator workloads — long reasoning
   over digest content consuming the completion budget — not a size-driven budget collapse
   and not an input-size refusal (the STAS-556/560 E2BIG class has a different signature).
3. **The live lever was the completion ceiling.** The 8192-token ceiling let the model
   stochastically burn the entire budget as reasoning (or return an empty completion).
   STAS-570 made the ceiling deployment-configurable; the founder stack runs it at 32768.
   A stored `context_window` data fix (131072 -> 262144 for credential a7a4d3a5, matching
   the endpoint's own declared `max_model_len`) was applied 2026-12-26 through the app's own
   Settings surface; its arithmetic effect on the ceiling derivation is nil, its measured
   effect was the post-fix success-rate change.

## Final outcome evidence (2026-12-29 12:00Z, full post-deploy window)

- Part-lane failures: **23 failed / 875 total = 0.95/h** vs the ~13/h baseline (saneca
  16/467, RunFusion 7/408). No hour above 2/h after 12-28 18:00Z.
- The original `output=1, reasoning=0` shape: **0 occurrences**. The 8 residual length stops
  are all reasoning-burn at the new ceiling (`output=32768, reasoning=32767` class).
- Watermarks: saneca drain 2026-09-09 -> **2026-09-10 19:30** (+1.5 d); RunFusion drain
  2026-09-14 -> **2026-12-29 08:20** (+~3.5 months). Both advanced at least a day.

## Residuals (distinct follow-ups, not this card's fix)

1. **Memory curator lane** — post-deploy runs failed on endpoint-side signatures distinct
   from this defect: a 1410 s wall-ceiling run with the feed unread (10:14Z) and a
   `write_page` tool-call whose arguments the local endpoint emitted as non-JSON, truncated
   mid-content (10:18Z). Chaining stopped; next scheduled run is the daily 09:58Z cron, so
   its watermark advance is deferred to that run.
2. **Signature (b) warning** — `Model "qwen" not found for provider "local". Using custom
   model id.` at 24 log rows/window, attributed mostly to the personal run_chat lane.