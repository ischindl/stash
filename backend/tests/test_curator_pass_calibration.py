"""What a curator's input character costs, and what one pass may be handed because of it.

The grant a curator pass receives is its run wall divided by this rate, so these tests
judge the arithmetic that decides how much feed a lane drains in a day. They are separate
from `test_scoped_curation.py` because the rate now has its own owner, its own table, and
one property the run tests cannot see: the grant feeds the number that sizes it.
"""

from datetime import UTC, datetime

import pytest
from cryptography.fernet import Fernet

from backend.config import settings
from backend.services import agent_auth, curator_calibration
from backend.services import scoped_curation_inputs as inputs
from backend.services import scoped_curation_service as curation


@pytest.fixture(autouse=True)
def _fernet(monkeypatch):
    """Credential storage is Fernet-encrypted; CI has no INTEGRATIONS_ENCRYPTION_KEY."""
    monkeypatch.setattr(settings, "INTEGRATIONS_ENCRYPTION_KEY", Fernet.generate_key().decode())


async def _samples(pool, key: str, samples: list[tuple[int, float]]) -> None:
    for characters, seconds in samples:
        await curator_calibration.observe(key, characters, seconds)


def test_an_unmeasured_route_answers_its_seed():
    """A route class nobody has priced yet still gets priced, by the shipped seed."""
    assert curator_calibration.seed_for("local:internal") == 0.12
    assert curator_calibration.seed_for("anthropic:external") == 0.32646


def test_a_key_that_was_never_priced_raises_naming_itself():
    """A new route family or lane must be priced by a person, not defaulted at runtime.

    A silent default is the exact defect this module replaces: one number serving every
    box on earth, read by no measurement.
    """
    with pytest.raises(ValueError, match="local:mystery") as refused:
        curator_calibration.seed_for("local:mystery")
    assert "SEED_SECONDS_PER_CHARACTER" in str(refused.value)


@pytest.mark.asyncio
async def test_the_oldest_price_is_the_window_not_the_mean(pool):
    """Twelve samples answer their slowest, which is STAS-458's rule: price the arm that
    binds, not the average of arms."""
    key = "local:internal"
    await _samples(pool, key, [(4_000, 480.0), (4_000, 200.0), (4_000, 400.0)])
    priced, source = await curator_calibration.price(key)
    assert source == "measured"
    assert priced == pytest.approx(480.0 / 4_000)


@pytest.mark.asyncio
async def test_a_thirteenth_sample_ends_the_oldest_ones_effect(pool):
    """The window is what makes the pessimistic price correctable in both directions.

    A slow pass cannot be averaged away, but it does age out: after twelve cheaper
    passes the lane is granted what its box can actually carry. A maximum without a
    window is a ratchet that only winds one way, and a fast box would stay granted as
    though it were the slowest machine on the network.
    """
    key = "local:internal"
    slow = (1_000, 900.0)
    cheap = (4_000, 200.0)
    await _samples(pool, key, [slow])
    await _samples(pool, key, [cheap] * (curator_calibration.SAMPLE_WINDOW - 1))
    at_twelve, _source = await curator_calibration.price(key)
    assert at_twelve == pytest.approx(slow[1] / slow[0])

    await _samples(pool, key, [cheap])
    at_thirteen, _source = await curator_calibration.price(key)
    assert at_thirteen == pytest.approx(cheap[1] / cheap[0])


@pytest.mark.asyncio
async def test_both_ways_of_naming_the_lane_agree(pool, monkeypatch):
    """`key_for` reads the route that answers; `key_from_configuration` reads the settings.

    Only the second is available where a budget is decided without a network knock --
    `drain_budget_of` runs on the feed read path. The two therefore mirror the
    deployment-first precedence, and this is what keeps that mirror from becoming a
    second source of truth: both families, both lanes, the same key, in every state of
    the three facts that decide it (deployment endpoint set or not, backend key set or
    not, account default marked or not).

    The flagged states are the ones STAS-511 added: an account that named a box has no
    `anthropic` lane even when the backend holds a key, so pricing its grant at the
    `anthropic` seed while its samples file under `local` would teach a lane a price it
    never pays. The endpoint state is the one STAS-538 added on top: a deployment-named
    box answers the scoped lanes above every account credential, so with it set the
    family is `local` whatever the account marked.

    A real user row is required, not a bare dict: the flag is a per-account fact, so an
    agent dict with no `user_id` gives the new reader nothing to ask about.
    """
    user_id = await pool.fetchval(
        "INSERT INTO users (name, display_name) VALUES ('pricing-mirror', 'pricing') RETURNING id"
    )
    box_id = await agent_auth.store_credential(
        user_id,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(
            "http://box:8000/v1", "qwen", 32768, thinking_format="none"
        ),
        name="box",
    )
    agent = {"curator_wiki": None, "user_id": user_id}
    for endpoint in (True, False):
        monkeypatch.setattr(
            settings, "SCOPED_MODEL_ENDPOINT", "http://deploy-box:8000/v1" if endpoint else None
        )
        monkeypatch.setattr(settings, "SCOPED_MODEL_ID", "qwen" if endpoint else None)
        for hosted in (True, False):
            monkeypatch.setattr(
                settings, "ANTHROPIC_API_KEY", "sk-ant-test-key" if hosted else None
            )
            for flagged in (True, False):
                await pool.execute(
                    "UPDATE users SET default_local_credential_id = $2 WHERE id = $1",
                    user_id,
                    box_id if flagged else None,
                )
                for wiki in ("internal", "external"):
                    agent["curator_wiki"] = wiki
                    # The route that answers a scoped run is the deployment's box when the
                    # deployment named one; otherwise the account's box whatever the
                    # backend holds; otherwise the hosted precedence. The mirror has to
                    # reproduce exactly that.
                    if endpoint:
                        route = curation.llm.local_route(
                            "http://deploy-box:8000/v1", "qwen", None, {}
                        )
                    elif flagged:
                        route = curation.llm.local_route("http://box:8000/v1", "qwen", None, {})
                    elif hosted:
                        route = curation.llm.anthropic_route()
                    else:
                        route = curation.llm.local_route("http://box:8000/v1", "qwen", None, {})
                    assert curator_calibration.key_for(route, agent) == (
                        await curator_calibration.key_from_configuration(agent)
                    ), (
                        f"endpoint={endpoint} hosted={hosted} flagged={flagged} {wiki} answers two ways"
                    )


def test_the_founder_wall_buys_four_thousand_five_hundred_characters():
    """The case this card exists for, at the founder's own numbers.

    A 570 s run wall priced at the `local:internal` seed grants 4,500 characters. Before
    this change the same wall granted 1,455, because the price was one constant pair
    measured once on one box -- and 1,455 characters is what a lane carrying 4,669,736
    unread documents drained per pass for five days.
    """
    rate = curator_calibration.seed_for("local:internal")
    assert curation.input_budget(570, rate, max_chars=8192) == 4_500


def test_a_cheap_measured_route_cannot_grant_an_unbounded_pass():
    """The grant feeds the price: a sample is `seconds / characters` and every pass pays
    a fixed cost of model turns, so a bigger grant measures a cheaper character, which
    grants more. A declared ceiling is the rung that stops the ladder.
    """
    bounded = curation.input_budget(570, 0.0367, max_chars=8192)
    assert bounded == 8192
    assert bounded * 0.0367 <= 570
    assert curation.input_budget(570, 0.0001, max_chars=8192) == 8192
    # A wall that cannot buy the ceiling is still granted by the wall, not by the cap.
    assert curation.input_budget(570, 0.12, max_chars=8192) < 8192


def test_a_clamped_grant_names_the_ceiling_that_bound_it(caplog):
    """A grant the ceiling stopped says so, because the wall did not.

    Below the clamp the wall is what bounds a grant and the number speaks for
    itself. Above it, the grant is the clamp and the wall is a lie about affordability:
    an operator reading `would buy 9 743` off a `handed 8 192` needs to know which of the
    two bound the pass, and a silent `min()` prints neither.
    """
    import logging

    with caplog.at_level(logging.INFO, logger="backend.services.scoped_curation_service"):
        granted = curation.input_budget(600, 0.0585, floor_chars=384, max_chars=8192)

    assert granted == 8192
    clamp_lines = [r for r in caplog.records if "curator grant clamped" in r.getMessage()]
    assert len(clamp_lines) == 1, "the clamp speaks exactly once per pass it clamps"
    message = clamp_lines[0].getMessage()
    # The number the wall WOULD have bought sits beside the ceiling that refused it, so the
    # line names both bounds and the reader can tell which one bit.
    assert "9743" in message, "the unclamped figure the ceiling replaced"
    assert "8192" in message
    assert "wall=600" in message
    # A grant the wall bounds stays silent: one log line per clamped pass is only truthful
    # if an unclamped pass prints none.
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="backend.services.scoped_curation_service"):
        curation.input_budget(600, 0.12, floor_chars=384, max_chars=8192)
    assert not [r for r in caplog.records if "curator grant clamped" in r.getMessage()]


def test_the_founders_honest_rates_buy_their_own_grant_ladder():
    """AC3 as arithmetic: the rates the founder lane measured for ITSELF are what its grant
    is priced at, so the ladder survives a founder box that is switched off.

    Every rate here is a real `curator_pass_samples` reading, and the wall is the founder's
    own: a 900 s ceiling gives an 870 s run wall, of which `_personal_price_of` pays the
    270 s write share and `input_budget` the 30 s commit, leaving the 600 s this calls with.

    The two poisoned rows (0,1958 and 0,3195 s per character, both filed as `seconds = 930.0`
    over a fraction of the wall's characters) are what a mixed-unit numerator produced: at
    the worst of them the same wall buys 2 732 characters, a fifth of what the digest's own
    measured readings say it should. The 0,12 seed is dearer than every honest row, which is
    why the purge's one-pass cost is a smaller grant and never a runaway one.
    """
    from backend.services.curation_service import PERSONAL_MINIMUM_GROUP_CHARS

    wall = 600  # 870 s run wall - 270 s write share, the personal lane's own arithmetic
    priced = curation.input_budget
    honest = {
        0.0933: 6_109,  # id 59, 2026-11-23
        0.1107: 5_149,  # id 53, 2026-11-23
        0.0585: 8_192,  # id 50, clamped from the 9 743 this wall would otherwise buy
    }
    for rate, expected in honest.items():
        assert (
            priced(wall, rate, floor_chars=PERSONAL_MINIMUM_GROUP_CHARS, max_chars=8192) == expected
        ), f"the founder's own {rate}s per character must buy {expected} characters"

    # The poisoned rate this card removes from the window, and the seed that replaces it
    # for exactly one pass: both are dearer than the honest band, and the ladder shows it.
    assert priced(wall, 0.2086, floor_chars=PERSONAL_MINIMUM_GROUP_CHARS, max_chars=8192) == 2_732
    assert priced(wall, 0.12, floor_chars=PERSONAL_MINIMUM_GROUP_CHARS, max_chars=8192) == 4_750


def test_a_wall_that_cannot_pay_for_a_commit_refuses_naming_the_rate():
    with pytest.raises(ValueError, match="cannot buy the cheapest pass") as refused:
        curation.input_budget(100, 0.12, max_chars=8192)
    message = str(refused.value)
    assert "0.12000s per character" in message
    assert "1024 characters" in message


def test_the_intake_wall_cannot_buy_the_cheapest_pass_at_the_poisoned_rate():
    """STAS-572's measured case, pinned as arithmetic so no pricing change can silently
    alter the gate's message or its wall invariant.

    The founder rows: a 1440 s ceiling minus the 30 s commit reserve gives the 1410 s
    run wall; the mixed-unit sample filed as 34 characters over a 220.148 s tool-loop
    phase prices the character at 6.47494 s; the loader's smallest batch is 1024
    characters. The gate must name every one of those numbers: 1024 * 6.47494 =
    6630.33856 s for the batch alone, plus the 30 s reserve, so a wall must reach
    6660.33856 s — far beyond the 1800 s hard worker ceiling, which is why the remedy
    is the sample's removal and never a raised wall.
    """
    with pytest.raises(ValueError, match="cannot buy the cheapest pass") as refused:
        curation.input_budget(1410, 6.47494, max_chars=8192)
    message = str(refused.value)
    assert "wall of 1410s" in message
    assert "1024 characters" in message
    assert "6630.3" in message, "the smallest batch's own cost, before the reserve"
    assert "6.47494s per character" in message
    assert "needs 30s of its own" in message
    assert "reach 6660.3s" in message, "batch plus reserve: the wall the gate demands"


@pytest.mark.asyncio
async def test_a_budget_below_the_smallest_document_names_both_numbers():
    """A caller that hands the loader a budget smaller than one slice gets an error, not
    an empty batch -- an empty batch is read as "nothing pending" and puts a lane to
    sleep, and as "raise the run ceiling" by a run that never reached the model.

    The guard is the function's first statement, so nothing here touches a database.
    """
    from uuid import UUID

    with pytest.raises(ValueError, match="cannot start a document") as refused:
        await inputs.load_batch(
            UUID(int=0),
            None,
            datetime.now(UTC),
            internal=True,
            generation=1,
            max_chars=256,
        )
    message = str(refused.value)
    assert "256" in message
    assert str(inputs.MINIMUM_DOCUMENT_CHARS) in message


def test_the_fill_floor_is_the_envelope_of_an_empty_event():
    """512 is not taste: it is the widest JSON envelope a schema-maximal `event_type`
    and `tool_name` render with no content inside. A slice below that bound
    binary-searches to zero characters, the offset never moves, and the cursor cannot
    advance -- which is the failure `run` reports as "cannot advance the curation cursor".
    """
    row = {
        "kind": "event",
        "event_type": "t" * 64,
        "tool_name": "u" * 128,
        "stamp": datetime(2026, 11, 20, 12, 0, tzinfo=UTC),
        "characters": 0,
    }
    empty_envelope = len(inputs.render_event(row, "", 0))
    assert empty_envelope < inputs.MINIMUM_DOCUMENT_CHARS
    assert inputs.MINIMUM_BATCH_CHARS >= inputs.MINIMUM_DOCUMENT_CHARS


@pytest.mark.asyncio
async def test_a_cut_pass_records_a_bound_that_shrinks_the_next_grant(pool):
    """A pass the wall cut committed nothing, so its only durable teaching is a lower
    bound: `wall / grant` over a slice it never finished, filed by a pass whose route had
    already answered turns.

    This bound happens to come out dearer than the seed the run was granted at - 570 over
    4 500 is 0,12667 against a 0,12 seed - and a filed row can only ever raise the
    window's maximum or leave it alone, never lower it. That is why its purpose is that
    the next run is granted *less*: a sample that could not lower a grant is how the
    founder lane died at the same wall every pass for five days, because nothing it
    learned was ever written down.
    """
    key = "local:internal"
    rate = curator_calibration.seed_for(key)
    granted = curation.input_budget(570, rate, max_chars=8192)
    assert granted == 4_500

    await curator_calibration.observe(key, characters=granted, seconds=570.0)

    corrected, source = await curator_calibration.price(key)
    assert source == "measured"
    assert corrected == pytest.approx(570 / 4_500)
    assert curation.input_budget(570, corrected, max_chars=8192) < granted


def test_the_resolver_reads_the_row_then_the_deployment_setting(monkeypatch):
    """The row's own clamp wins; a NULL row is the deployment's declared setting, read
    at call time.

    The same three claims `turn_ceiling_seconds` earns: an override binds, a NULL row
    answers the setting, and monkeypatching the setting moves the NULL row's answer --
    which is only true because the setting is read at call time, not aliased at import.
    """
    assert curation.max_pass_input_chars({"max_pass_input_chars": 32768}) == 32768
    assert curation.max_pass_input_chars({"max_pass_input_chars": None}) == (
        settings.CURATOR_MAX_PASS_INPUT_CHARS
    )
    monkeypatch.setattr(settings, "CURATOR_MAX_PASS_INPUT_CHARS", 4096)
    assert curation.max_pass_input_chars({"max_pass_input_chars": None}) == 4096
    # The override ignores the retuned deployment number: one row, one ceiling.
    assert curation.max_pass_input_chars({"max_pass_input_chars": 32768}) == 32768


def test_the_per_lane_clamp_binds_where_the_wall_does_not():
    """The A/B's whole claim in arithmetic: rozvrh's 1410 s wall at the 2026-12-09
    measured 0.0320 s/char affords 43,125 characters, so the clamp is the binding term
    -- and a lane granted 32,768 is granted 32,768, not 8,192.
    """
    wall, rate = 1410, 0.0320
    assert curation.input_budget(wall, rate, max_chars=8192) == 8192
    assert curation.input_budget(wall, rate, max_chars=32768) == 32768


def test_input_budget_without_a_resolved_clamp_is_a_type_error():
    """`max_chars` has no default: a caller that has not resolved the clamp fails loudly
    instead of silently shipping the old constant.
    """
    with pytest.raises(TypeError):
        curation.input_budget(570, 0.12)


@pytest.mark.asyncio
async def test_a_sample_without_characters_is_refused(pool):
    with pytest.raises(ValueError, match="needs characters"):
        await curator_calibration.observe("local:internal", characters=0, seconds=12.0)
