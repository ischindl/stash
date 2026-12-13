import { describe, expect, it } from "vitest";

import type { Curator } from "@/lib/api";
import { drainGuardSentence, drainSwitchedOffSentence } from "@/lib/curator-drain";

function row(over: Partial<Curator>): Curator {
  return {
    id: "cur-x",
    name: "Curator",
    model_provider: null,
    model_id: null,
    credential_id: null,
    digest_provider: null,
    digest_model_id: null,
    run_mode: "scheduled",
    schedule_cron: "0 2 * * *",
    curator_wiki: "internal",
    curator_folder_id: null,
    curated_through: null,
    last_run_at: null,
    last_run_outcome: null,
    last_run_error: null,
    next_run_at: null,
    turn_timeout_seconds: null,
    effective_turn_timeout_seconds: 720,
    month_run_count: 0,
    month_run_anchor: "2026-09-01",
    chain_stop_guard: null,
    chain_stop_at: null,
    ...over,
  };
}

describe("drainGuardSentence", () => {
  it("says nothing for a row that never stopped a chain", () => {
    expect(drainGuardSentence(row({}))).toBeNull();
  });

  it("names what stopped the chain, for every token of the vocabulary", () => {
    // The vocabulary is closed: five tokens, one writer. Each sentence has to say
    // the stop and the lever, because a bare token asks the reader to go find the
    // log line that wrote it.
    expect(drainGuardSentence(row({ chain_stop_guard: "curator_off" }))).toContain("switched off");
    expect(drainGuardSentence(row({ chain_stop_guard: "outcome_not_ran" }))).toContain(
      "did not run to completion",
    );
    expect(drainGuardSentence(row({ chain_stop_guard: "no_progress" }))).toContain(
      "advanced nothing",
    );
    expect(drainGuardSentence(row({ chain_stop_guard: "no_pending_input" }))).toContain(
      "nothing left to read",
    );
    expect(drainGuardSentence(row({ chain_stop_guard: "not_pro" }))).toContain("allowance");
  });

  it("names a token outside the table instead of rendering nothing", () => {
    // The one writer gained a stop the sentences have not caught up with: the row
    // says the token by name, because a guard the row cannot phrase still stopped.
    const sentence = drainGuardSentence(row({ chain_stop_guard: "some_new_guard" }));
    expect(sentence).toContain("some_new_guard");
  });
});

describe("drainSwitchedOffSentence", () => {
  it("says nothing for a lane with a schedule", () => {
    expect(drainSwitchedOffSentence(row({ schedule_cron: "0 2 * * *" }))).toBeNull();
  });

  it("names both levers for a switched-off lane", () => {
    const sentence = drainSwitchedOffSentence(row({ schedule_cron: null }));
    expect(sentence).toContain("switched off");
    expect(sentence).toContain("Drain now");
    expect(sentence).toContain("set a schedule");
  });
});