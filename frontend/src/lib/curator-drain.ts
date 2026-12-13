import type { Curator } from "@/lib/api";

// The chain-stop guard vocabulary, one sentence per token. The column is written by
// exactly one place (`record_chain_stop` in `backend/services/agent_service.py`) over
// exactly these five tokens, and each sentence says what stopped the chain and what
// the operator can do about it — never a bare token, because a bare token asks the
// reader to go find the log line that wrote it.
const GUARD_SENTENCES: Record<string, string> = {
  curator_off:
    "The chain stopped here because this lane is switched off. A scheduled pass will not " +
    "continue it: switch the lane back on to chain passes again, or press Drain now to " +
    "read the backlog in one pass.",
  outcome_not_ran:
    "The chain stopped here because the last pass did not run to completion. The backlog " +
    "is unchanged; the next scheduled tick will try again.",
  no_progress:
    "The chain stopped here because the last pass advanced nothing — it committed no pass " +
    "to chain onto. The backlog is unchanged.",
  no_pending_input:
    "The chain stopped here because a pass found nothing left to read: the feed's next " +
    "page was empty.",
  not_pro:
    "The chain stopped here because the account's allowance declined the next pass. The " +
    "backlog is unchanged and will be read again when the allowance permits.",
};

/** What the row says about the guard that last stopped this lane's chain, or null
 *  when the row has never stopped one.
 *
 *  A token outside the table means the one writer gained a stop the sentences have
 *  not caught up with; the row then names the token itself rather than rendering
 *  nothing, because a guard the row cannot phrase is still a guard that stopped. */
export function drainGuardSentence(curator: Curator): string | null {
  const token = curator.chain_stop_guard;
  if (token === null) return null;
  const sentence = GUARD_SENTENCES[token];
  if (sentence === undefined) return `The chain stopped here: guard ${token}.`;
  return sentence;
}

/** What the row says about a lane whose schedule is switched off. The Idle badge
 *  says the state; this says what it costs — nothing resumes the lane's chain on
 *  its own, and the two levers the operator has. */
export function drainSwitchedOffSentence(curator: Curator): string | null {
  if (curator.schedule_cron !== null) return null;
  return (
    "This lane is switched off: nothing will resume its chain on its own. Press Drain " +
    "now to read the unread backlog, or set a schedule to bring the lane back on."
  );
}