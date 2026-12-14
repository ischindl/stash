# STAS-537 — a wall-cut drain part requeues its own slot instead of ending the chain

Before, a folder lane's drain part that the run wall cut ended the day: the cut committed
nothing, so the hand-off to the personal catch-up chain stopped at `guard=no_progress` —
the chain's progress gate exists to stop paid retries on a pass that gets nowhere — and
the part's slot sat idle until the next coordinator dispatch, roughly twenty hours a day
on the lanes the founder stack measured.

A cut part now hands back its own slot: the claim its dispatch held is cleared in the
same statement that counts the cut, and the part re-dispatches itself as the same
unmetered dispatch the coordinator makes, fifteen seconds out like every other chain hop.
The requeue is counted, not endless: `MAX_PART_CUT_REQUEUES` (2) bounds requeues per
claim, because part dispatches run unmetered and no allowance rations them — without a
counted ceiling a part that cannot fit its wall would re-dispatch forever. Both outcomes
print with the module's guard vocabulary: `guard=part_cut_requeue` carries the cut count
and the ceiling; `guard=part_cut_ceiling` is the operator's signal that a part genuinely
does not fit its wall and the slot waits for a real dispatch. A part that commits forward
earns its requeues back: the committed-edge write resets the counter, so a cut after a
commit is a fresh ladder.

The catch-up chain is untouched for the un-parted lane — its progress gate still refuses
a cut that checkpointed nothing — and the part's own failure still re-raises: the
exception is the worker's record of the cut and the account is already filed. The
requeue is not a spin by construction either: a cut pass files its price of the read at
the whole wall and the calibration answers the maximum of its window, so every requeue is
granted a smaller slice than the cut before it.

Pinned by the rewritten `test_a_part_the_wall_cuts_requeues_its_own_slot_and_never_the_chain`
in `backend/tests/test_drain_fan_out.py` plus the claim-handback, the ceiling, and the
counter-reset tests beside it; the guard tokens are named in `docs/running-stash.md` and
`docs/testing.md`.