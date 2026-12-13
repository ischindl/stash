---
"stash": patch
---

Every curator row now says which guard stopped its chain, and every row carries a Drain
control with an honest projection of what the unread backlog costs.

**What users get:** a stopped curator chain is no longer only a log line. The guard that
ended it — `curator_off`, `outcome_not_ran`, `no_progress`, `no_pending_input`, `not_pro`
— is recorded on the row (`chain_stop_guard`/`chain_stop_at`, one writer,
`record_chain_stop`) and cleared when the next pass actually starts, and Settings →
Curators states it in plain language on the row that stopped it. A switched-off lane
says what that costs and what restores it. Every curator row — workspace, shared-wiki,
and every project lane alike — carries a **Drain now** control: one press dispatches the
existing full-history task (`run_curator_now(full_history=True)`), refused in a fixed
order before anything is dispatched (404 unknown or foreign lane, 402/503 a lane that
cannot run, 402 a spent allowance, 409 a caught-up lane quoting the row's own unread
number). The backlog line beside the button carries a projection — "about N min of
reading projected (not a finish time)" — priced over the row's own unread range through
the grant's own authority (`input_budget`), windowed to 72 hours, and read by nothing in
the chain.

**The daily cron only STARTS a chain.** The press adds no scheduler, no beat entry, and
no second chain: the passes that follow re-dispatch themselves (the catch-up chain's
`countdown=15` hop, or the part coordinator on a planned drain) until a guard ends it.
A switched-off lane still runs the one pass, and on the chain shapes its next hop then
stops at `guard=curator_off` — now readable on the row rather than only in the log.

**Honest limits.** The projection is a cost, not a promise: the lane is still receiving
events while it is read, so `estimated_minutes` is what the backlog costs, never when
the lane will be caught up, and both figures read HIGH by design (a pass that commits
early costs less than its wall). A lane that cannot price itself (no run wall that can
buy a pass) answers `None` and still gets its count. The refused 409 number is the
folder-aware readout's `distinct_events`, which can in principle differ from the chain's
own `_pending_input` finish question; the two numbers are deliberately not merged. A row
whose wiki names no feed is skipped by name on the list route rather than rendered blank.
The live press verification (a real drain descending on the running stack) is deferred to
the operator stack — the route, refusals, chain shapes, and estimate arithmetic are
pinned by tests in this change.