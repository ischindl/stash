"""What one input character costs a curator, per route class, learned from real passes.

This rate is what sizes a curator's input slice: `scoped_curation_service.input_budget`
divides a run wall by it, so the number is not a statistic but a budget. It was one
shipped constant pair (95 s per 291 characters, STAS-458) that no measurement ever read
back, while the very log line quoting it reported `seconds_per_character=` between
0.0367 and 0.4198 on the same box. A price 3-9x too slow is a batch 3-9x too small,
which is how a founder's lane drained 43,160 characters in a day behind a backlog of
4,669,736 documents.

The key is `route_class:curator_wiki`, not the model id. A pass's wall is the sum of its
scopes' tool loops, and the scope set is a property of the lane (`internal` reads one
scope, `external` runs one loop per end user in the batch), while a new model id on the
same box must not become an unpriced key that hard-fails a running lane.

`price` answers the most expensive of the last `SAMPLE_WINDOW` samples rather than their
mean, which is STAS-458's rule -- price the slowest arm, not the average. The window is
what makes that correction two-directional: a slow pass cannot be forgotten by being
averaged away, but it does age out, so a box that got faster is granted more after
twelve cheaper passes rather than never.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from ..config import settings
from ..database import get_pool
from . import agent_auth

if TYPE_CHECKING:
    from . import llm

SAMPLE_WINDOW = 12

# One number per key, each with the measurement it came from. An unknown key raises
# rather than defaulting: a silently unpriced route is the defect this module replaces.
SEED_SECONDS_PER_CHARACTER = {
    # STAS-458's sample on the hosted route: 95 s of model turn over 291 characters.
    "anthropic:internal": 0.32646,
    "anthropic:external": 0.32646,
    # The founder's vLLM box on 2026-11-20 completed passes at 0.0367-0.12
    # seconds per character; the pessimistic end of that band is priced, per the
    # rule above.
    "local:internal": 0.12,
    # An external pass runs one tool loop per end user whose input is in the batch
    # and has never been priced on its own, so it keeps the hosted figure rather
    # than inheriting a single-scope lane's measurement.
    "local:external": 0.32646,
}


def key_for(route: llm.Route, agent: dict) -> str:
    """The calibration key of a run, from the route that will answer it."""
    return f"{route.route_class}:{agent['curator_wiki']}"


async def key_from_configuration(agent: dict) -> str:
    """The same key answered without a route, for a caller that must not knock.

    The endpoint the deployment named answers first, because it answers the scoped
    lanes above every account credential: with `SCOPED_MODEL_ENDPOINT` set, a scoped
    run's samples file under `local` no matter which account owns the lane. Next the
    account's own default, because an account that named a box has no `anthropic` lane
    at all: pricing its grant at the `anthropic` seed while its samples file under
    `local` is the two-sources-of-truth defect this function exists to avoid, in the one
    direction a route would not have caught. Only for an account with no default does
    the family fall out of `settings.ANTHROPIC_API_KEY`, and no local endpoint is probed
    to answer a budget question.

    `test_curator_pass_calibration` pins the two namings equal in every state (the
    deployment endpoint set or not, the backend key set or not, the account default
    marked or not) for both curator lanes -- the one test that keeps this mirror from
    becoming a second source of truth.
    """
    if settings.SCOPED_MODEL_ENDPOINT is not None:
        family = "local"
    elif await agent_auth.default_credential_id(UUID(str(agent["user_id"]))):
        family = "local"
    else:
        family = "anthropic" if settings.ANTHROPIC_API_KEY else "local"
    return f"{family}:{agent['curator_wiki']}"


def seed_for(key: str) -> float:
    if key not in SEED_SECONDS_PER_CHARACTER:
        raise ValueError(
            f"no seed price for curator route {key!r}: a new route class or curator "
            "lane must be priced in SEED_SECONDS_PER_CHARACTER before it can run"
        )
    return SEED_SECONDS_PER_CHARACTER[key]


async def price(key: str) -> tuple[float, str]:
    """Seconds one character costs this route, and whether a pass or the seed said so."""
    seed = seed_for(key)
    async with get_pool().acquire() as conn:
        rows = await conn.fetch(
            "SELECT seconds_per_character FROM curator_pass_samples "
            "WHERE calibration_key=$1 ORDER BY observed_at DESC, id DESC LIMIT $2",
            key,
            SAMPLE_WINDOW,
        )
    if not rows:
        return seed, "seed"
    return max(float(row["seconds_per_character"]) for row in rows), "measured"


async def observe(key: str, characters: int, seconds: float) -> None:
    """Record what one pass cost, as one sample `price` may later read.

    The row carries arithmetic only, so what a row may claim is the caller's business.
    A caller whose pass never had a provider answer measured nothing and must not call:
    its milliseconds over a whole grant are an order of magnitude cheaper than reality.
    A caller that consumed turns and did not finish its slice passes a lower bound
    instead of a measurement - `wall / grant` over a slice the pass never finished is a
    floor on the cost of a character. Because `price` answers the maximum of the window,
    a bound can raise the price when the pass genuinely was slow and can leave it
    unchanged, and a cheap row can never lower that maximum today; its only power is to
    push a dearer sample out of the window, and that eviction is the defect.
    """
    if characters <= 0:
        raise ValueError(f"a calibration sample needs characters, got {characters}")
    if seconds <= 0:
        raise ValueError(f"a calibration sample needs wall-seconds, got {seconds}")
    seed_for(key)
    async with get_pool().acquire() as conn:
        await conn.execute(
            "INSERT INTO curator_pass_samples "
            "(calibration_key, characters, seconds, seconds_per_character) "
            "VALUES ($1, $2, $3, $4)",
            key,
            characters,
            seconds,
            seconds / characters,
        )
